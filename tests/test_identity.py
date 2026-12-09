"""Regression tests for persistent camera identities and migration previews."""

from __future__ import annotations

import importlib
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

PACKAGE = "hubble_identity_test"
package = ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).parents[1] / "custom_components" / "hubble_connected")
]
sys.modules[PACKAGE] = package

identity = importlib.import_module(f"{PACKAGE}.identity")
migration = importlib.import_module(f"{PACKAGE}.migration")
local = importlib.import_module(f"{PACKAGE}.local")
MAC = "mac:020000000001"
OTHER_MAC = "mac:020000000002"
REG = "cloud:AA1667-test-registration"
OTHER_REG = "cloud:AA1667-other-registration"
OLD_IP = "192.168.1.15"
NEW_IP = "192.168.1.25"


def obs(route, *keys):
    return identity.Observation(route, frozenset(keys))


def camera(reg=REG, mac="02:00:00:00:00:01"):
    return SimpleNamespace(
        registration_id=reg.removeprefix("cloud:"), mac_address=mac, name="Same name"
    )


def row(entity, unique, device="device-a", disabled=False):
    return migration.RegistryRow(entity, unique, device, disabled)


def device(*keys, device_id="device-a", shared=False):
    return migration.RegistryDevice(device_id, frozenset(keys), shared)


class IdentityTests(unittest.TestCase):
    def test_hardware_mac_normalization(self):
        for value in ("02-00-00-00-00-01", "02:00:00:00:00:01", "020000000001"):
            self.assertEqual(identity.normalize_hardware_mac(value), MAC[4:])
        for value in (
            "00:00:00:00:00:00",
            "ff:ff:ff:ff:ff:ff",
            "bad020000000001",
            "01:00:00:00:00:01",
        ):
            self.assertEqual(identity.normalize_hardware_mac(value), "")

    def test_legacy_lan_anchor_preserves_all_entity_ids_after_dhcp(self):
        old = identity.Anchor(OLD_IP, frozenset({MAC}))
        first = identity.resolve([obs(OLD_IP, MAC)], {}, [old])
        second = identity.resolve([obs(NEW_IP, MAC)], first.aliases, [old])
        for suffix in (
            "camera",
            "temperature",
            "night_vision",
            "brightness_setting",
            "connectivity",
        ):
            self.assertEqual(second.entity_id(NEW_IP, suffix), f"{OLD_IP}:{suffix}")
        self.assertEqual(
            identity.device_identifier(second.prefix(NEW_IP)), f"camera:{OLD_IP}"
        )

    def test_reused_ip_with_new_mac_cannot_inherit_old_identity(self):
        old = identity.Anchor(OLD_IP, frozenset({MAC}))
        first = identity.resolve([obs(OLD_IP, MAC)], {}, [old])
        second = identity.resolve([obs(OLD_IP, OTHER_MAC)], first.aliases, [old])
        self.assertEqual(second.prefix(OLD_IP), OTHER_MAC)
        self.assertNotEqual(second.entity_id(OLD_IP, "camera"), f"{OLD_IP}:camera")

    def test_new_local_camera_stable_when_cloud_appears_and_disappears(self):
        first = identity.resolve([obs(OLD_IP, MAC)], {})
        second = identity.resolve(
            [obs(NEW_IP, MAC, REG), obs(REG, REG, MAC)], first.aliases
        )
        third = identity.resolve([obs(REG, REG)], second.aliases)
        fourth = identity.resolve([obs(NEW_IP, MAC)], third.aliases)
        self.assertEqual(first.prefix(OLD_IP), second.prefix(NEW_IP))
        self.assertEqual(second.prefix(NEW_IP), second.prefix(REG))
        self.assertEqual(third.prefix(REG), fourth.prefix(NEW_IP))
        self.assertEqual(fourth.prefix(NEW_IP), MAC)

    def test_saved_alias_connects_cloud_without_mac_and_local_route(self):
        initial = identity.resolve([obs(REG, REG, MAC)], {})
        result = identity.resolve([obs(REG, REG), obs(NEW_IP, MAC)], initial.aliases)
        self.assertFalse(result.blocked)
        self.assertEqual(result.prefix(REG), result.prefix(NEW_IP))

    def test_cloud_registration_reappears_with_contradictory_mac(self):
        first = identity.resolve([obs(REG, REG, MAC)], {})
        second = identity.resolve([obs(REG, REG, OTHER_MAC)], first.aliases)
        self.assertEqual(second.blocked, {REG})
        self.assertGreater(second.conflicts, 0)
        self.assertEqual(second.aliases, first.aliases)

    def test_cloud_only_camera_without_mac_is_stable(self):
        first = identity.resolve([obs(REG, REG)], {})
        second = identity.resolve([obs(REG, REG)], first.aliases)
        self.assertEqual(second.entity_id(REG, "camera"), f"{REG}:camera")
        self.assertFalse(second.blocked)

    def test_two_cloud_records_with_shared_mac_remain_distinct(self):
        observations = identity.observations_for_cameras(
            (camera(), camera(OTHER_REG)), (), {}
        )
        result = identity.resolve(observations, {})
        self.assertNotEqual(result.prefix(REG), result.prefix(OTHER_REG))
        self.assertEqual(result.macs, {})
        self.assertGreater(result.conflicts, 0)

    def test_same_name_different_macs_does_not_merge(self):
        result = identity.resolve(
            identity.observations_for_cameras(
                (camera(), camera(OTHER_REG, "02:00:00:00:00:02")), (), {}
            ),
            {},
        )
        self.assertNotEqual(result.prefix(REG), result.prefix(OTHER_REG))

    def test_active_legacy_camera_wins_over_disabled_verified_duplicate(self):
        anchors = (
            identity.Anchor(OLD_IP, frozenset({MAC})),
            identity.Anchor(REG, frozenset({REG}), False),
        )
        result = identity.resolve([obs(REG, REG, MAC), obs(NEW_IP, MAC)], {}, anchors)
        self.assertFalse(result.blocked)
        self.assertEqual(result.prefix(REG), OLD_IP)
        self.assertEqual(result.historical_prefixes[REG], OLD_IP)

    def test_unverified_1667_orphan_never_associated_by_name_or_model(self):
        anchors = (
            identity.Anchor(OLD_IP, frozenset({MAC})),
            identity.Anchor(REG, frozenset({REG}), False),
            identity.Anchor(OTHER_REG, frozenset({OTHER_REG}), False),
        )
        result = identity.resolve([obs(NEW_IP, MAC)], {}, anchors)
        self.assertEqual(result.prefix(NEW_IP), OLD_IP)
        self.assertNotIn(REG, result.historical_prefixes)
        self.assertNotIn(OTHER_REG, result.historical_prefixes)

    def test_two_active_legacy_identities_are_not_merged(self):
        anchors = (
            identity.Anchor(OLD_IP, frozenset({MAC})),
            identity.Anchor(REG, frozenset({REG})),
        )
        result = identity.resolve([obs(REG, REG, MAC), obs(NEW_IP, MAC)], {}, anchors)
        self.assertFalse(result.blocked)
        self.assertEqual(result.conflicted, {REG, NEW_IP})
        self.assertEqual(result.prefix(REG), REG)
        self.assertEqual(result.prefix(NEW_IP), OLD_IP)
        self.assertEqual(result.macs, {})
        self.assertEqual(result.aliases, {})

    def test_existing_3667_uses_its_cloud_anchor(self):
        reg = "cloud:AA3667-test"
        anchor = identity.Anchor(reg, frozenset({reg, MAC}))
        result = identity.resolve([obs(NEW_IP, MAC), obs(reg, reg)], {}, (anchor,))
        self.assertFalse(result.blocked)
        self.assertEqual(result.prefix(NEW_IP), reg)
        self.assertEqual(result.entity_id(NEW_IP, "temperature"), f"{reg}:temperature")

    def test_unverified_ip_cannot_take_over_known_identity(self):
        result = identity.resolve([obs(OLD_IP)], {MAC: OLD_IP})
        self.assertIn(OLD_IP, result.blocked)
        self.assertEqual(result.provisional, 1)

    def test_manual_vm85_is_stable_without_hardware_mac(self):
        key = "manual:opaque-vm85"
        result = identity.resolve([obs(key, key)], {})
        self.assertEqual(result.entity_id(key, "camera"), f"{key}:camera")
        self.assertEqual(result.provisional, 0)

    def test_udid_is_only_reused_after_mac_corroboration(self):
        udid = "verified-udid-a1234567"
        spec = local.HubbleLocalCameraSpec("Camera", OLD_IP)
        first = identity.resolve(
            identity.observations_for_cameras(
                (), (spec,), {OLD_IP: MAC[4:]}, {OLD_IP: udid}
            ),
            {},
        )
        self.assertIn(identity.udid_alias(udid), first.aliases)
        self.assertNotIn(udid, repr(first))
        new = replace(spec, host=NEW_IP)
        second = identity.resolve(
            identity.observations_for_cameras(
                (), (new,), {}, {NEW_IP: udid}, first.aliases
            ),
            first.aliases,
        )
        self.assertEqual(second.prefix(NEW_IP), MAC)
        unverified = identity.resolve(
            identity.observations_for_cameras((), (new,), {}, {NEW_IP: udid}), {}
        )
        self.assertEqual(unverified.provisional, 1)

    def test_duplicate_udid_never_links_different_hardware(self):
        udid = "shared-udid-1234567"
        specs = (
            local.HubbleLocalCameraSpec("Same", OLD_IP),
            local.HubbleLocalCameraSpec("Same", NEW_IP),
        )
        result = identity.resolve(
            identity.observations_for_cameras(
                (),
                specs,
                {OLD_IP: MAC[4:], NEW_IP: OTHER_MAC[4:]},
                {OLD_IP: udid, NEW_IP: udid},
            ),
            {},
        )
        self.assertNotIn(identity.udid_alias(udid), result.aliases)
        self.assertNotEqual(result.prefix(OLD_IP), result.prefix(NEW_IP))
        self.assertGreater(result.conflicts, 0)

    def test_two_local_routes_with_one_mac_are_not_arbitrarily_selected(self):
        result = identity.resolve([obs(OLD_IP, MAC), obs(NEW_IP, MAC)], {})
        self.assertEqual(result.blocked, {OLD_IP, NEW_IP})


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.rows = (
            row("camera.renamed", f"{OLD_IP}:camera"),
            row("sensor.renamed", f"{REG}:temperature", disabled=True),
            row("camera.old_disabled", f"{REG}:camera", "device-b", True),
        )
        self.devices = {
            "device-a": device(MAC),
            "device-b": device(REG, device_id="device-b"),
        }
        self.resolution = identity.resolve(
            [obs(REG, REG, MAC), obs(NEW_IP, MAC)],
            {},
            migration.registry_anchors(self.rows, self.devices),
        )

    def test_preview_retains_legacy_sensor_until_explicit_approval(self):
        plan = migration.plan_migration(self.resolution, self.rows, self.devices)
        self.assertEqual(len(plan.actions), 1)
        action = plan.actions[0]
        self.assertEqual(action.entity_id, "sensor.renamed")
        self.assertEqual(action.old_unique_id, f"{REG}:temperature")
        self.assertEqual(action.new_unique_id, f"{OLD_IP}:temperature")
        self.assertEqual(
            self.resolution.entity_id(NEW_IP, "temperature"), action.old_unique_id
        )
        self.assertEqual(
            self.resolution.entity_id(NEW_IP, "camera"), f"{OLD_IP}:camera"
        )
        self.assertNotIn(
            "camera.old_disabled", [item.entity_id for item in plan.actions]
        )
        self.assertNotIn(REG, repr(plan))
        self.assertNotIn(OLD_IP, repr(plan))

    def test_collision_does_not_remove_or_overwrite_either_entity(self):
        rows = self.rows + (row("sensor.canonical", f"{OLD_IP}:temperature"),)
        plan = migration.plan_migration(self.resolution, rows, self.devices)
        self.assertEqual(plan.actions, ())
        self.assertEqual(plan.conflicts, 1)

    def test_second_start_after_migration_is_idempotent(self):
        plan = migration.plan_migration(self.resolution, self.rows, self.devices)
        action = plan.actions[0]
        rows = tuple(
            replace(item, unique_id=action.new_unique_id)
            if item.entity_id == action.entity_id
            else item
            for item in self.rows
        )
        again = identity.resolve(
            [obs(NEW_IP, MAC), obs(REG, REG)],
            self.resolution.aliases,
            migration.registry_anchors(rows, self.devices),
        )
        self.assertFalse(again.blocked)
        self.assertEqual(
            migration.plan_migration(again, rows, self.devices).actions, ()
        )
        self.assertTrue(rows[1].disabled)

    def test_different_registry_devices_never_auto_merge(self):
        rows = (
            row("camera.active", f"{OLD_IP}:camera"),
            row("sensor.other", f"{REG}:temperature", "device-b", True),
        )
        plan = migration.plan_migration(self.resolution, rows, self.devices)
        self.assertEqual(plan.actions, ())

    def test_shared_device_not_migrated(self):
        devices = {**self.devices, "device-a": device(MAC, shared=True)}
        self.assertFalse(
            migration.plan_migration(self.resolution, self.rows, devices).actions
        )

    def test_approved_plan_updates_only_unique_id_after_global_preflight(self):
        plan = migration.plan_migration(self.resolution, self.rows, self.devices)
        action = plan.actions[0]
        entry = SimpleNamespace(entry_id="entry-a")
        original = SimpleNamespace(
            config_entry_id=entry.entry_id,
            platform="hubble_connected",
            device_id=action.device_id,
            unique_id=action.old_unique_id,
            name="Custom name",
            disabled_by="user",
        )
        registry = Mock()
        registry.async_get.return_value = original
        registry.async_get_entity_id.return_value = None
        helpers = ModuleType("homeassistant.helpers")
        helpers.entity_registry = SimpleNamespace(async_get=lambda _hass: registry)
        with patch.dict(sys.modules, {"homeassistant.helpers": helpers}):
            self.assertFalse(migration.apply_approved_migration(None, entry, plan, []))
            registry.async_update_entity.assert_not_called()
            registry.async_get_entity_id.return_value = "sensor.collision"
            self.assertFalse(
                migration.apply_approved_migration(None, entry, plan, plan.serialize())
            )
            registry.async_update_entity.assert_not_called()
            registry.async_get_entity_id.return_value = None
            self.assertTrue(
                migration.apply_approved_migration(None, entry, plan, plan.serialize())
            )
        registry.async_update_entity.assert_called_once_with(
            "sensor.renamed", new_unique_id=f"{OLD_IP}:temperature"
        )
        self.assertEqual(original.name, "Custom name")
        self.assertEqual(original.disabled_by, "user")

    def test_diagnostic_preview_is_not_the_private_serialized_plan(self):
        plan = migration.plan_migration(self.resolution, self.rows, self.devices)
        self.assertIn(REG, json.dumps(plan.serialize()))
        self.assertNotIn(REG, repr(plan))
        self.assertNotIn("device-a", repr(plan))

    def test_three_active_cameras_and_two_unverified_1667_entries(self):
        third_mac = "mac:020000000003"
        reg_3667 = "cloud:AA3667-synthetic"
        parking = "192.168.1.30"
        rows = (
            row("camera.salon_salon", f"{OLD_IP}:camera", "salon"),
            row("camera.chambre_parking", f"{parking}:camera", "parking"),
            row(
                "camera.chambre_des_enfants_chambre_des_enfants",
                f"{reg_3667}:camera",
                "chambre",
            ),
            row("camera.orpheline_1", f"{REG}:camera", "orphan-a", True),
            row("camera.orpheline_2", f"{OTHER_REG}:camera", "orphan-b", True),
        )
        devices = {
            "salon": device(MAC, device_id="salon"),
            "parking": device(OTHER_MAC, device_id="parking"),
            "chambre": device(third_mac, reg_3667, device_id="chambre"),
            "orphan-a": device(REG, device_id="orphan-a"),
            "orphan-b": device(OTHER_REG, device_id="orphan-b"),
        }
        resolution = identity.resolve(
            [
                obs(NEW_IP, MAC),
                obs(parking, OTHER_MAC),
                obs(reg_3667, reg_3667, third_mac),
            ],
            {},
            migration.registry_anchors(rows, devices),
        )
        plan = migration.plan_migration(resolution, rows, devices)
        runtime = SimpleNamespace(
            identity=resolution,
            identity_migration=plan,
            direct_rtsp_endpoints={NEW_IP: None, parking: None},
            orbweb_streams=(SimpleNamespace(unique_id=rows[2].unique_id),),
        )
        review = migration.review_counts(runtime, rows)
        self.assertEqual(plan.actions, ())
        self.assertEqual(review["historical_camera_entries"], 2)
        self.assertEqual(review["confirmed_duplicate_entries"], 0)
        self.assertEqual(review["blocked_routes"], 0)
        self.assertEqual(resolution.entity_id(NEW_IP, "camera"), rows[0].unique_id)
        self.assertEqual(resolution.entity_id(parking, "camera"), rows[1].unique_id)
        self.assertEqual(resolution.entity_id(reg_3667, "camera"), rows[2].unique_id)
        for value in (REG, OTHER_REG, OLD_IP, "camera.orpheline_1"):
            self.assertNotIn(value, json.dumps(review))


class ResidualDeviceTests(unittest.TestCase):
    def setUp(self):
        self.entry_id = "entry-a"
        self.residual = SimpleNamespace(
            id="residual",
            config_entry_id=self.entry_id,
            identifiers={("hubble_connected", REG)},
            connections=set(),
            serial_number=None,
            via_device_id=None,
        )
        self.parking = SimpleNamespace(
            id="parking",
            config_entry_id=self.entry_id,
            identifiers={("hubble_connected", f"camera:{OLD_IP}")},
            connections={("mac", "02:00:00:00:00:01")},
            serial_number=None,
            via_device_id=None,
        )
        self.resolution = identity.Resolution(
            prefixes={NEW_IP: OLD_IP, REG: OLD_IP},
            aliases={REG: OLD_IP, MAC: OLD_IP},
        )
        self.entities = {"parking": [row("camera.parking", f"{OLD_IP}:camera")]}

    def allowed(self, *additional_devices):
        return migration.can_remove_residual_device(
            self.residual,
            self.entry_id,
            self.resolution,
            (self.residual, self.parking, *additional_devices),
            lambda device_id: self.entities.get(device_id, []),
        )

    def test_confirmed_superseded_alias_is_removable(self):
        self.assertTrue(self.allowed())
        self.assertEqual(self.resolution.aliases[REG], OLD_IP)

    def test_disabled_entity_prevents_device_removal(self):
        self.entities["residual"] = [
            row("camera.offline", f"{REG}:camera", disabled=True)
        ]
        self.assertFalse(self.allowed())

    def test_unknown_or_offline_canonical_identity_is_protected(self):
        self.resolution.aliases.pop(REG)
        self.assertFalse(self.allowed())
        self.resolution.aliases[REG] = REG
        self.assertFalse(self.allowed())

    def test_hardware_or_serial_present_prevents_removal(self):
        self.residual.connections = {("mac", "02:00:00:00:00:02")}
        self.assertFalse(self.allowed())
        self.residual.connections = set()
        self.residual.serial_number = "serial"
        self.assertFalse(self.allowed())

    def test_canonical_device_requires_matching_hardware_and_entities(self):
        self.parking.connections = {("mac", "02:00:00:00:00:02")}
        self.assertFalse(self.allowed())
        self.parking.connections = {("mac", "02:00:00:00:00:01")}
        self.entities.clear()
        self.assertFalse(self.allowed())

    def test_conflicting_route_cannot_be_removed(self):
        self.resolution.conflicted.add(REG)
        self.assertFalse(self.allowed())
        self.resolution.conflicted.clear()
        self.resolution.blocked.add(NEW_IP)
        self.resolution.blocked.add(REG)
        self.assertFalse(self.allowed())

    def test_duplicate_canonical_device_is_ambiguous(self):
        second = SimpleNamespace(**vars(self.parking))
        second.id = "other-parking"
        self.assertFalse(self.allowed(second))

    def test_dependency_or_foreign_identifier_prevents_removal(self):
        child = SimpleNamespace(via_device_id="residual")
        self.assertFalse(self.allowed(child))
        self.residual.identifiers.add(("other", "external"))
        self.assertFalse(self.allowed())

    def test_modern_ownership_does_not_access_deprecated_property(self):
        class Modern:
            config_entry_id = "entry-a"

            @property
            def config_entries(self):
                raise AssertionError("Deprecated property accessed")

        self.assertTrue(migration.exclusively_owned(Modern(), "entry-a"))
        self.assertFalse(migration.exclusively_owned(Modern(), "other"))

    def test_legacy_owner_must_be_exclusive(self):
        legacy = SimpleNamespace(config_entries={"entry-a"})
        self.assertTrue(migration.exclusively_owned(legacy, "entry-a"))
        legacy.config_entries.add("other")
        self.assertFalse(migration.exclusively_owned(legacy, "entry-a"))


if __name__ == "__main__":
    unittest.main()

"""Synthetic coverage for conservative entity admission."""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class Coordinator:
    def __init__(self, *, model="0864", backend="cloud"):
        self.cameras = {
            "camera": SimpleNamespace(model_code=model, firmware_version="1.0.0")
        }
        self.data = {}
        self.listeners = []
        if backend == "orbweb_http":
            self.bindings = {}

    def async_add_listener(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def notify(self):
        for callback in self.listeners:
            callback()


class AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        package = "hubble_admission_test"
        pkg = ModuleType(package)
        pkg.__path__ = [
            str(Path(__file__).parents[1] / "custom_components/hubble_connected")
        ]
        helpers = ModuleType("homeassistant.helpers")
        helpers.entity_registry = SimpleNamespace(
            async_get=lambda hass: hass.registry,
            async_entries_for_config_entry=lambda registry, _entry: registry.rows,
        )
        helpers.device_registry = SimpleNamespace(async_get=lambda hass: hass.devices)
        device_module = ModuleType("homeassistant.helpers.device_registry")
        device_module.DeviceInfo = dict
        with patch.dict(
            sys.modules,
            {
                package: pkg,
                "homeassistant.helpers": helpers,
                "homeassistant.helpers.device_registry": device_module,
            },
        ):
            cls.admission = importlib.import_module(f"{package}.entity_admission")
            cls.runtime = importlib.import_module(f"{package}.runtime_diagnostics")

    def setUp(self):
        self.obs = self.runtime.CapabilityObservations()

        class Registry:
            def __init__(self):
                self.rows = []

            def async_get_entity_id(self, domain, _integration, unique_id):
                return next(
                    (
                        r.entity_id
                        for r in self.rows
                        if r.domain == domain and r.unique_id == unique_id
                    ),
                    None,
                )

        device = SimpleNamespace(
            id="device",
            identifiers={("hubble_connected", "old")},
            connections=set(),
            config_entry_id="entry",
        )
        devices = SimpleNamespace(
            async_get=lambda key: device if key == "device" else None,
            async_get_device=lambda **kwargs: device,
        )
        self.hass = SimpleNamespace(registry=Registry(), devices=devices)
        self.entry = SimpleNamespace(
            entry_id="entry",
            async_on_unload=lambda callback: None,
            runtime_data=SimpleNamespace(
                identity=SimpleNamespace(blocked_entity_ids=set()),
                capabilities=self.obs,
                camera_aliases={"cloud:camera": "CAM-A", "local": "CAM-A"},
            ),
        )
        self.output = []

    def candidate(self, coordinator, suffix="temperature", host=None):
        attributes = {"coordinator": coordinator, "unique_id": f"id:{suffix}"}
        attributes["_host" if host else "_registration_id"] = host or "camera"
        return SimpleNamespace(**attributes)

    def setup(self, candidates, platform="sensor"):
        self.admission.setup_admitted_entities(
            self.hass, self.entry, self.output.extend, candidates, platform
        )

    def test_video_only_empty_and_late_read_once(self):
        c = Coordinator()
        entity = self.candidate(c)
        self.obs.update("CAM-A", "cloud", {"temperature": None})
        self.setup([entity])
        self.assertEqual(self.output, [])
        self.obs.update("CAM-A", "cloud", {"temperature": 22.5})
        c.notify()
        c.notify()
        self.assertEqual(self.output, [entity])

    def test_cloud_value_does_not_validate_lan_or_control(self):
        c = Coordinator()
        local = Coordinator()
        local.data["local"] = SimpleNamespace(
            model_code="0864", firmware_version="1.0.0"
        )
        lan_entity = self.candidate(local, host="local")
        cloud_entity = self.candidate(c)
        self.obs.update("CAM-A", "cloud", {"temperature": 20})
        self.setup([lan_entity, cloud_entity])
        self.assertEqual(self.output, [cloud_entity])
        self.setup([self.candidate(c, "night_vision")], "select")
        self.assertEqual(self.output, [cloud_entity])

    def test_existing_entity_survives_failure_and_restart(self):
        c = Coordinator()
        entity = self.candidate(c)
        self.hass.registry.rows.append(
            SimpleNamespace(
                domain="sensor",
                unique_id=entity.unique_id,
                disabled_by="user",
                entity_id="sensor.renamed",
                device_id="device",
            )
        )
        self.obs.update(
            "CAM-A", "cloud", {"temperature": None}, unavailable=("temperature",)
        )
        self.setup([entity])
        self.assertEqual(self.output, [entity])
        self.assertEqual(self.hass.registry.rows[0].entity_id, "sensor.renamed")
        self.assertEqual(self.hass.registry.rows[0].disabled_by, "user")
        self.assertEqual(self.hass.registry.rows[0].device_id, "device")

    def test_verified_write_and_other_model(self):
        with patch.dict(
            self.admission._VERIFIED_WRITES,
            {("3667", "orbweb_http", "1.0.0"): frozenset({"ceiling_mount"})},
        ):
            self.assertEqual(
                self.admission.admission_reason(
                    self.obs,
                    "CAM-A",
                    "orbweb_http",
                    "ceiling_mount",
                    "3667",
                    "1.0.0",
                    True,
                ),
                "confirmed",
            )
            self.assertEqual(
                self.admission.admission_reason(
                    self.obs,
                    "CAM-A",
                    "orbweb_http",
                    "ceiling_mount",
                    "3667",
                    "1.0.1",
                    True,
                ),
                "unverified",
            )
        self.assertEqual(
            self.admission.admission_reason(
                self.obs, "CAM-A", "orbweb_http", "ceiling_mount", "0864", "1.0.0", True
            ),
            "unverified",
        )
        self.assertEqual(
            self.admission.admission_reason(
                self.obs, "CAM-A", "cloud", "ceiling_mount", "3667", "1.0.0", True
            ),
            "unverified",
        )

    def test_exact_verified_control_is_admitted_without_a_write(self):
        coordinator = Coordinator(model="3667", backend="orbweb_http")
        control = self.candidate(coordinator, "ceiling_mount")
        with patch.dict(
            self.admission._VERIFIED_WRITES,
            {("3667", "orbweb_http", "1.0.0"): frozenset({"ceiling_mount"})},
        ):
            self.setup([control], "switch")
        self.assertEqual(self.output, [control])

    def test_no_known_firmware_assumed_for_production_controls(self):
        for model, backend in (("1667", "local_http"), ("3667", "orbweb_http")):
            for firmware in (None, "1.0.0", "unknown"):
                self.assertEqual(
                    self.admission.admission_reason(
                        self.obs,
                        "CAM-A",
                        backend,
                        "ceiling_mount",
                        model,
                        firmware,
                        True,
                    ),
                    "unverified",
                )

    def test_composite_or_other_entry_device_is_not_reregistered(self):
        for overrides in (
            {"config_entry_id": "other"},
            {"config_entry_id": "entry", "has_composite_identifiers": True},
            {"config_entry_id": "entry", "is_composite_device": True},
        ):
            self.assertFalse(
                self.admission.device_belongs_to_entry(
                    SimpleNamespace(**overrides), "entry"
                )
            )

    def test_new_entity_conflicting_device_evidence_is_not_added(self):
        coordinator = Coordinator()
        entity = self.candidate(coordinator)
        entity.device_info = {
            "identifiers": {("hubble_connected", "identity-a")},
            "connections": {("mac", "02:00:00:00:00:01")},
        }
        device_a = SimpleNamespace(id="a")
        device_b = SimpleNamespace(id="b")
        self.hass.devices.async_get_device = lambda **kw: (
            device_a if "identifiers" in kw else device_b
        )
        self.obs.update("CAM-A", "cloud", {"temperature": 20})
        self.setup([entity])
        self.assertEqual(self.output, [])

    def test_existing_entry_with_missing_device_is_not_reassigned(self):
        coordinator = Coordinator()
        entity = self.candidate(coordinator)
        self.hass.registry.rows.append(
            SimpleNamespace(
                domain="sensor",
                unique_id=entity.unique_id,
                device_id="missing",
                entity_id="sensor.existing",
                disabled_by=None,
            )
        )
        self.setup([entity])
        self.assertEqual(self.output, [])
        self.assertEqual(self.hass.registry.rows[0].device_id, "missing")

    def test_camera_and_backend_isolation_and_temporary_failure(self):
        self.obs.update("CAM-A", "cloud", {"temperature": 22})
        self.assertEqual(
            self.admission.admission_reason(
                self.obs, "CAM-B", "cloud", "temperature", "0864", "1.0.0", False
            ),
            "unverified",
        )
        self.assertEqual(
            self.admission.admission_reason(
                self.obs, "CAM-A", "local_http", "temperature", "0864", "1.0.0", False
            ),
            "unverified",
        )
        self.obs.update(
            "CAM-A", "cloud", {"temperature": None}, unavailable=("temperature",)
        )
        self.assertEqual(
            self.admission.admission_reason(
                self.obs, "CAM-A", "cloud", "temperature", "0864", "1.0.0", False
            ),
            "temporary_failure",
        )

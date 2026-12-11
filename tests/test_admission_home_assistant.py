"""Exercise entity admission against Home Assistant's actual registries."""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant runtime not installed"
)
class TestAdmissionHomeAssistant(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant import bootstrap, loader
        from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import device_registry, entity_registry
        from homeassistant.helpers.entity_platform import EntityPlatform
        from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

        package = "hubble_admission_ha"
        module = ModuleType(package)
        module.__path__ = [
            str(
                Path(__file__).resolve().parents[1]
                / "custom_components/hubble_connected"
            )
        ]
        module.HubbleConfigEntry = object
        self.enterContext(patch.dict(sys.modules, {package: module}))
        identity = importlib.import_module(f"{package}.identity")
        runtime = importlib.import_module(f"{package}.runtime_diagnostics")
        self.admission = importlib.import_module(f"{package}.entity_admission")
        self.sensor = importlib.import_module(f"{package}.sensor")

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "custom_components").symlink_to(
            Path(__file__).resolve().parents[1] / "custom_components",
            target_is_directory=True,
        )
        self.hass = HomeAssistant(str(directory))
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        self.hass.config.skip_pip = True
        loader.async_setup(self.hass)
        self.assertIs(await bootstrap.async_from_config_dict({}, self.hass), self.hass)
        self.entry = ConfigEntry(
            data={},
            disabled_by=ConfigEntryDisabler.USER,
            discovery_keys=MappingProxyType({}),
            domain="hubble_connected",
            minor_version=1,
            options={},
            source="user",
            subentries_data=(),
            title="Fixture",
            unique_id=None,
            version=2,
        )
        await self.hass.config_entries.async_add(self.entry)
        self.entry.disabled_by = None
        self.registry = entity_registry.async_get(self.hass)
        self.devices = device_registry.async_get(self.hass)
        self.old_device = self.devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={("hubble_connected", "legacy-device")},
            name="User device",
        )
        self.new_device = self.devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={("hubble_connected", "other-device")},
            name="Other device",
        )
        self.coordinator = DataUpdateCoordinator(
            self.hass,
            logging.getLogger(__name__),
            name="synthetic",
            config_entry=self.entry,
        )
        self.coordinator.data = {}
        self.coordinator.identity = identity.Resolution()
        self.coordinator.cameras = {
            "fixture": SimpleNamespace(
                registration_id="fixture",
                model_code="0864",
                firmware_version="3.0.0",
                mac_address=None,
                name="Fixture",
            )
        }
        self.entry.runtime_data = SimpleNamespace(
            identity=self.coordinator.identity,
            capabilities=runtime.CapabilityObservations(),
            camera_aliases={"cloud:fixture": "CAM-A"},
        )
        self.platform = EntityPlatform(
            hass=self.hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name="hubble_connected",
            platform=None,
            scan_interval=timedelta(seconds=60),
            entity_namespace=None,
        )
        self.platform.config_entry = self.entry
        self.addAsyncCleanup(self.platform.async_reset)

    async def test_existing_entities_keep_device_name_id_and_disabled_state(self):
        from homeassistant.helpers.entity_registry import RegistryEntryDisabler

        setup_admitted_entities = self.admission.setup_admitted_entities
        HubbleCommandTemperatureSensor = self.sensor.HubbleCommandTemperatureSensor
        HubbleCommandWifiStrengthSensor = self.sensor.HubbleCommandWifiStrengthSensor
        HubbleCommandVideoBitrateSensor = self.sensor.HubbleCommandVideoBitrateSensor

        temperature = HubbleCommandTemperatureSensor(
            self.coordinator, "fixture", "cloud"
        )
        wifi = HubbleCommandWifiStrengthSensor(self.coordinator, "fixture", "cloud")
        bitrate = HubbleCommandVideoBitrateSensor(self.coordinator, "fixture", "cloud")
        old = self.registry.async_get_or_create(
            "sensor",
            "hubble_connected",
            temperature.unique_id,
            config_entry=self.entry,
            device_id=self.old_device.id,
            suggested_object_id="custom_temperature",
        )
        disabled = self.registry.async_get_or_create(
            "sensor",
            "hubble_connected",
            wifi.unique_id,
            config_entry=self.entry,
            device_id=self.old_device.id,
            suggested_object_id="custom_wifi",
            disabled_by=RegistryEntryDisabler.USER,
        )
        old_id, disabled_id = old.entity_id, disabled.entity_id
        no_device = self.registry.async_get_or_create(
            "sensor",
            "hubble_connected",
            bitrate.unique_id,
            config_entry=self.entry,
            suggested_object_id="old_bitrate",
        )
        orphan = self.registry.async_get_or_create(
            "binary_sensor",
            "hubble_connected",
            "cloud:fixture:connectivity",
            config_entry=self.entry,
            suggested_object_id="legacy_connectivity",
        )
        video = self.registry.async_get_or_create(
            "camera",
            "hubble_connected",
            "cloud:fixture:camera",
            config_entry=self.entry,
            device_id=self.old_device.id,
            suggested_object_id="existing_live",
        )
        before = {
            row.entity_id: (row.unique_id, row.device_id, row.disabled_by)
            for row in self.registry.entities.values()
        }
        additions = []
        setup_admitted_entities(
            self.hass,
            self.entry,
            additions.extend,
            [temperature, wifi, bitrate],
            "sensor",
        )
        self.assertEqual(len(additions), 3)
        await self.platform.async_add_entities(additions)
        after = {
            row.entity_id: (row.unique_id, row.device_id, row.disabled_by)
            for row in self.registry.entities.values()
        }
        self.assertEqual(before, after)
        self.assertEqual(self.registry.async_get(old_id).device_id, self.old_device.id)
        self.assertEqual(
            self.registry.async_get(disabled_id).disabled_by, RegistryEntryDisabler.USER
        )
        self.assertEqual(self.devices.async_get(self.old_device.id).name, "User device")
        self.assertIsNone(self.hass.states.get(disabled_id))
        self.assertIn(old_id, self.platform.entities)
        self.assertIsNone(self.registry.async_get(no_device.entity_id).device_id)
        self.assertIsNone(self.registry.async_get(orphan.entity_id).device_id)
        self.assertEqual(
            self.registry.async_get(video.entity_id).device_id, self.old_device.id
        )

        # Reload the platform with transiently unavailable data, as after a restart.
        await self.platform.async_reset()
        additions = []
        restarted = HubbleCommandTemperatureSensor(self.coordinator, "fixture", "cloud")
        setup_admitted_entities(
            self.hass, self.entry, additions.extend, [restarted], "sensor"
        )
        await self.platform.async_add_entities(additions)
        self.assertEqual(self.registry.async_get(old_id).device_id, self.old_device.id)
        self.assertEqual(
            self.registry.async_get(old_id).unique_id, temperature.unique_id
        )
        self.assertEqual(
            self.registry.async_get(disabled_id).disabled_by, RegistryEntryDisabler.USER
        )
        self.assertEqual(
            before,
            {
                row.entity_id: (row.unique_id, row.device_id, row.disabled_by)
                for row in self.registry.entities.values()
            },
        )

        # A fresh valid value adds a previously unknown sensor once, on update.
        new_sensor = HubbleCommandWifiStrengthSensor(
            self.coordinator, "fixture", "cloud"
        )
        new_sensor._attr_unique_id = "cloud:fixture:new_wifi"
        additions = []
        setup_admitted_entities(
            self.hass, self.entry, additions.extend, [new_sensor], "sensor"
        )
        self.assertEqual(additions, [])
        self.entry.runtime_data.capabilities.update("CAM-A", "cloud", {"new_wifi": 42})
        self.coordinator.async_update_listeners()
        self.coordinator.async_update_listeners()
        self.assertEqual(additions, [new_sensor])
        await self.platform.async_add_entities(additions)
        self.assertIsNotNone(
            self.registry.async_get_entity_id(
                "sensor", "hubble_connected", "cloud:fixture:new_wifi"
            )
        )

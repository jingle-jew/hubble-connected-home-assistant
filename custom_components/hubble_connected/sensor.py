"""Read-only sensors for local Hubble cameras."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HubbleConfigEntry
from .const import DOMAIN
from .coordinator import (
    HubbleCloudCoordinator,
    HubbleLocalCoordinator,
    HubbleOrbwebCommandCoordinator,
)
from .entity import (
    HubbleLocalEntity,
    cloud_camera_device_info,
    entity_unique_id,
    unique_entities,
)
from .readings_7101 import Hubble7101ReadCoordinator, ReadingKey

_READINGS_7101 = {
    description.key: description
    for description in (
        SensorEntityDescription(
            key="temperature",
            translation_key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=1,
        ),
        SensorEntityDescription(
            key="video_bitrate",
            translation_key="reported_video_bitrate",
            native_unit_of_measurement="kbit/s",
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:speedometer",
        ),
        SensorEntityDescription(
            key="brightness",
            translation_key="brightness",
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:brightness-6",
        ),
        SensorEntityDescription(
            key="night_vision_code",
            translation_key="night_vision_code",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        SensorEntityDescription(
            key="image_flip_code",
            translation_key="image_flip_code",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    )
}


async def async_setup_entry(
    hass,
    entry: HubbleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up local measurements for every configured camera."""
    coordinator = entry.runtime_data.local_coordinator
    entities: list[SensorEntity] = []
    if coordinator is not None:
        for spec in entry.runtime_data.local_entity_specs:
            entities.extend(
                (
                    HubbleTemperatureSensor(coordinator, spec.host),
                    HubbleWifiStrengthSensor(coordinator, spec.host),
                    HubbleVideoBitrateSensor(coordinator, spec.host),
                )
            )
        for spec in entry.runtime_data.image_level_entity_specs:
            entities.extend(
                (
                    HubbleBrightnessSensor(coordinator, spec.host),
                    HubbleContrastSensor(coordinator, spec.host),
                )
            )
    cloud_coordinator = entry.runtime_data.cloud_coordinator
    if cloud_coordinator is not None:
        for camera in entry.runtime_data.cloud_command_cameras:
            entities.extend(
                (
                    HubbleCommandTemperatureSensor(
                        cloud_coordinator,
                        camera.registration_id,
                        "cloud_publish_command",
                    ),
                    HubbleCommandWifiStrengthSensor(
                        cloud_coordinator,
                        camera.registration_id,
                        "cloud_publish_command",
                    ),
                    HubbleCommandVideoBitrateSensor(
                        cloud_coordinator,
                        camera.registration_id,
                        "cloud_publish_command",
                    ),
                )
            )
    orbweb_coordinator = entry.runtime_data.orbweb_command_coordinator
    if orbweb_coordinator is not None:
        for camera in entry.runtime_data.orbweb_command_cameras:
            entities.extend(
                (
                    HubbleCommandTemperatureSensor(
                        orbweb_coordinator,
                        camera.registration_id,
                        "local_orbweb_http",
                    ),
                    HubbleCommandWifiStrengthSensor(
                        orbweb_coordinator,
                        camera.registration_id,
                        "local_orbweb_http",
                    ),
                    HubbleCommandVideoBitrateSensor(
                        orbweb_coordinator,
                        camera.registration_id,
                        "local_orbweb_http",
                    ),
                    HubbleCommandBrightnessSensor(
                        orbweb_coordinator,
                        camera.registration_id,
                        "local_orbweb_http",
                    ),
                )
            )
    if (readings_7101 := entry.runtime_data.readings_7101) is not None:
        identity = entry.runtime_data.identity
        registry = er.async_get(hass)
        # Explicit user-provided associations may retain an old unbound sensor.
        # Automatic ARP discovery alone is not proof that a legacy IP is safe.
        manual_specs = {
            spec.cloud_registration_id: spec
            for spec in entry.runtime_data.local_camera_specs
            if spec.source == "cloud_manual"
            and not spec.identity_conflict
            and spec.host not in identity.blocked
        }
        for key in readings_7101.sources:
            registration_id, field = key
            route = f"cloud:{registration_id}"
            if route in identity.blocked:
                continue
            device = cloud_camera_device_info(
                readings_7101.cameras[registration_id], identity
            )
            unique_id = identity.entity_id(route, field)
            if (spec := manual_specs.get(registration_id)) is not None and (
                identity.prefix(spec.host) == identity.prefix(route)
            ):
                legacy_id = f"{spec.host}:{field}"
                old_entity_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, legacy_id
                )
                old = registry.async_get(old_entity_id) if old_entity_id else None
                if (
                    old is not None
                    and old.config_entry_id == entry.entry_id
                    and old.device_id is None
                    and registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                    is None
                ):
                    unique_id = legacy_id
            entities.append(Hubble7101Sensor(readings_7101, key, unique_id, device))
    entities = list(unique_entities(entities, entry.runtime_data.identity))
    for entity in entities:
        if isinstance(entity, Hubble7101Sensor):
            entity.coordinator.sensor_ids[entity._key] = entity.unique_id
    async_add_entities(entities)


class Hubble7101Sensor(CoordinatorEntity[Hubble7101ReadCoordinator], SensorEntity):
    """Expose one independent reading without interpreting camera setting codes."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: Hubble7101ReadCoordinator,
        key: ReadingKey,
        unique_id: str,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self.entity_description = _READINGS_7101[key[1]]
        self._attr_unique_id = unique_id
        self._attr_device_info = device
        self._attr_extra_state_attributes = {"source": coordinator.sources[key]}

    @property
    def available(self) -> bool:
        return self._key in self.coordinator.data

    @property
    def native_value(self) -> float | int | None:
        return self.coordinator.data.get(self._key)


type HubbleCommandCoordinator = HubbleCloudCoordinator | HubbleOrbwebCommandCoordinator


class HubbleCommandSensor(CoordinatorEntity[HubbleCommandCoordinator], SensorEntity):
    """Base sensor read through a camera command transport."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _value_field: str

    def __init__(
        self,
        coordinator: HubbleCommandCoordinator,
        registration_id: str,
        unique_suffix: str,
        source: str,
    ) -> None:
        super().__init__(coordinator)
        self._registration_id = registration_id
        self._source = source
        self._attr_unique_id = entity_unique_id(
            coordinator, f"cloud:{registration_id}", unique_suffix
        )

    @property
    def available(self) -> bool:
        data = self.coordinator.data.get(self._registration_id)
        return data is not None and getattr(data, self._value_field) is not None

    @property
    def native_value(self) -> float | int | None:
        data = self.coordinator.data.get(self._registration_id)
        return getattr(data, self._value_field) if data is not None else None

    @property
    def device_info(self) -> DeviceInfo:
        return cloud_camera_device_info(
            self.coordinator.cameras[self._registration_id],
            getattr(self.coordinator, "identity", None),
        )

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {"source": self._source}


class HubbleCommandTemperatureSensor(HubbleCommandSensor):
    """Temperature read through a camera command transport."""

    _attr_translation_key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1
    _value_field = "temperature"

    def __init__(
        self,
        coordinator: HubbleCommandCoordinator,
        registration_id: str,
        source: str,
    ) -> None:
        super().__init__(coordinator, registration_id, "temperature", source)


class HubbleCommandWifiStrengthSensor(HubbleCommandSensor):
    """Wi-Fi quality read through a camera command transport."""

    _attr_translation_key = "wifi_strength"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:wifi"
    _value_field = "wifi_strength"

    def __init__(
        self,
        coordinator: HubbleCommandCoordinator,
        registration_id: str,
        source: str,
    ) -> None:
        super().__init__(coordinator, registration_id, "wifi_strength", source)


class HubbleCommandVideoBitrateSensor(HubbleCommandSensor):
    """Video bitrate read through a camera command transport."""

    _attr_translation_key = "video_bitrate"
    _attr_native_unit_of_measurement = "kbit/s"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:speedometer"
    _value_field = "video_bitrate"

    def __init__(
        self,
        coordinator: HubbleCommandCoordinator,
        registration_id: str,
        source: str,
    ) -> None:
        super().__init__(coordinator, registration_id, "video_bitrate", source)


class HubbleCommandBrightnessSensor(HubbleCommandSensor):
    """Image brightness read through the mapped 3667 command service."""

    _attr_translation_key = "brightness"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:brightness-6"
    _value_field = "brightness"

    def __init__(
        self,
        coordinator: HubbleOrbwebCommandCoordinator,
        registration_id: str,
        source: str,
    ) -> None:
        super().__init__(coordinator, registration_id, "brightness", source)


class HubbleTemperatureSensor(HubbleLocalEntity, SensorEntity):
    """Temperature reported by the camera's local Nuvoton API."""

    _attr_has_entity_name = True
    _attr_translation_key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator, host)
        self._attr_unique_id = entity_unique_id(coordinator, host, "temperature")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data.get(self._host)
        return data.temperature if data is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {"host": self._host, "source": "local_http"}


class HubbleWifiStrengthSensor(HubbleLocalEntity, SensorEntity):
    """Camera-reported Wi-Fi quality percentage."""

    _attr_has_entity_name = True
    _attr_translation_key = "wifi_strength"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:wifi"

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator, host)
        self._attr_unique_id = entity_unique_id(coordinator, host, "wifi_strength")

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data.get(self._host)
        return data.wifi_strength if data is not None else None


class HubbleVideoBitrateSensor(HubbleLocalEntity, SensorEntity):
    """Current video bitrate selected by the camera."""

    _attr_has_entity_name = True
    _attr_translation_key = "video_bitrate"
    _attr_native_unit_of_measurement = "kbit/s"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:speedometer"

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator, host)
        self._attr_unique_id = entity_unique_id(coordinator, host, "video_bitrate")

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data.get(self._host)
        return data.video_bitrate if data is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, str | int]:
        data = self.coordinator.data.get(self._host)
        attributes: dict[str, str | int] = {"host": self._host}
        if data is None:
            return attributes
        for key in (
            "resolution",
            "soc_version",
            "timezone",
            "night_vision",
            "speaker_volume",
        ):
            value = getattr(data, key)
            if value is not None:
                attributes[key] = value
        return attributes


class HubbleBrightnessSensor(HubbleLocalEntity, SensorEntity):
    """Current image brightness level reported by the camera."""

    _attr_translation_key = "brightness"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:brightness-6"

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator, host)
        self._attr_unique_id = entity_unique_id(coordinator, host, "brightness")

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data.get(self._host)
        return data.brightness if data is not None else None


class HubbleContrastSensor(HubbleLocalEntity, SensorEntity):
    """Current image contrast level reported by the camera."""

    _attr_translation_key = "contrast"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:contrast-circle"

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator, host)
        self._attr_unique_id = entity_unique_id(coordinator, host, "contrast")

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data.get(self._host)
        return data.contrast if data is not None else None

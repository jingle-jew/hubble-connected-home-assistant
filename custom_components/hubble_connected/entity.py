"""Shared entities for local Hubble cameras."""

from __future__ import annotations

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .cloud import HubbleCloudCamera
from .const import DOMAIN, MODEL_NAMES
from .coordinator import HubbleLocalCoordinator, HubbleOrbwebCommandCoordinator
from .identity import Resolution, device_identifier


def entity_unique_id(coordinator, route: str, suffix: str) -> str:
    """Resolve an entity's registry identity independently of its coordinator key."""
    identity = getattr(coordinator, "identity", None)
    return (
        identity.entity_id(route, suffix)
        if identity is not None
        else f"{route}:{suffix}"
    )


def unique_entities(entities, identity: Resolution):
    """Do not register duplicate or unresolved suffixes on competing backends."""
    seen = set()
    for entity in entities:
        unique_id = entity.unique_id
        if unique_id in seen or unique_id in identity.blocked_entity_ids:
            continue
        seen.add(unique_id)
        yield entity


def cloud_camera_device_info(
    camera: HubbleCloudCamera,
    identity: Resolution | None = None,
) -> DeviceInfo:
    """Identify the same device across cloud telemetry and local video."""
    route = f"cloud:{camera.registration_id}"
    prefix = identity.prefix(route) if identity is not None else route
    mac = identity.macs.get(route) if identity is not None else camera.mac_address
    return DeviceInfo(
        identifiers={(DOMAIN, device_identifier(prefix))},
        connections=({(dr.CONNECTION_NETWORK_MAC, mac)} if mac else set()),
        name=camera.name,
        manufacturer="Hubble Connected / Motorola",
        model=(
            f"Hubble camera ({camera.model_code})"
            if camera.model_code
            else "Hubble camera"
        ),
        sw_version=camera.firmware_version,
    )


def local_camera_device_info(
    spec, data, identity: Resolution | None = None
) -> DeviceInfo:
    """Use the same device for local telemetry and direct video."""
    model_code = data.model_code if data is not None else None
    model = MODEL_NAMES.get(model_code or "", "Hubble LAN camera")
    if model_code:
        model = f"{model} ({model_code})"
    mac = (
        identity.macs.get(spec.host)
        if identity is not None
        else (data.mac if data is not None and data.mac else spec.cloud_mac)
    )
    prefix = identity.prefix(spec.host) if identity is not None else spec.host
    return DeviceInfo(
        identifiers={(DOMAIN, device_identifier(prefix))},
        connections={(dr.CONNECTION_NETWORK_MAC, mac)} if mac else set(),
        name=spec.name,
        manufacturer="Hubble Connected / Motorola",
        model=model,
        sw_version=data.firmware_version if data is not None else None,
    )


class HubbleLocalEntity(CoordinatorEntity[HubbleLocalCoordinator]):
    """Base entity attached to a physical Hubble camera device."""

    _attr_has_entity_name = True
    _value_field: str | None = None

    def __init__(self, coordinator: HubbleLocalCoordinator, host: str) -> None:
        super().__init__(coordinator)
        self._host = host

    @property
    def available(self) -> bool:
        data = self.coordinator.data.get(self._host)
        return (
            data is not None
            and data.available
            and (
                self._value_field is None
                or getattr(data, self._value_field) is not None
            )
        )

    @property
    def device_info(self) -> DeviceInfo | None:
        if hasattr(self, "_preserved_device_info"):
            return self._preserved_device_info
        data = self.coordinator.data.get(self._host)
        spec = self.coordinator.clients[self._host].spec
        return local_camera_device_info(
            spec,
            data,
            getattr(self.coordinator, "identity", None),
        )


class HubbleOrbwebCommandEntity(CoordinatorEntity[HubbleOrbwebCommandCoordinator]):
    """Base entity for controls carried through a 3667 Orbweb mapping."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HubbleOrbwebCommandCoordinator,
        registration_id: str,
    ) -> None:
        super().__init__(coordinator)
        self._registration_id = registration_id

    @property
    def device_info(self) -> DeviceInfo | None:
        if hasattr(self, "_preserved_device_info"):
            return self._preserved_device_info
        return cloud_camera_device_info(
            self.coordinator.cameras[self._registration_id],
            getattr(self.coordinator, "identity", None),
        )

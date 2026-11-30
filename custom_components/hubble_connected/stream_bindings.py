"""Build camera stream bindings without coupling cloud video to LAN metadata."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from .cloud import HubbleCloudCamera
from .const import DIRECT_RTSP_PASSWORD, DIRECT_RTSP_PATH, DIRECT_RTSP_USERNAME
from .discovery import normalize_mac
from .local import HubbleLocalCameraSpec
from .manual_orbweb import ManualOrbwebCamera

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HubbleOrbwebStreamBinding:
    """Non-lossy link between one owned cloud camera and an Orbweb stream."""

    key: str
    name: str = field(repr=False)
    unique_id: str
    device_identifier: str
    route_host: str | None = field(repr=False)
    target_id: str = field(repr=False)
    auth_password: str = field(repr=False)
    auth_account: str | None = field(default=None, repr=False)
    rtsp_port: int = 6667
    rtsp_path: str = DIRECT_RTSP_PATH
    rtsp_username: str = field(default=DIRECT_RTSP_USERNAME, repr=False)
    rtsp_password: str = field(default=DIRECT_RTSP_PASSWORD, repr=False)
    model: str = "Hubble LAN camera"
    registration_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class HubbleOrbwebCommandBinding:
    """Route one 3667 command service through an Orbweb LAN mapping."""

    registration_id: str
    key: str
    route_host: str | None
    target_id: str = field(repr=False)
    auth_password: str = field(repr=False)


def build_manual_orbweb_stream_binding(
    camera: ManualOrbwebCamera,
) -> HubbleOrbwebStreamBinding:
    """Build an isolated stream binding for an owner-provisioned camera."""
    return HubbleOrbwebStreamBinding(
        key=camera.key,
        name=camera.name,
        unique_id=camera.unique_id,
        device_identifier=camera.key,
        route_host=camera.host,
        target_id=camera.target_id,
        auth_account=camera.auth_account,
        auth_password=camera.auth_password,
        rtsp_port=camera.rtsp_port,
        rtsp_path=camera.rtsp_path,
        rtsp_username=camera.rtsp_username,
        rtsp_password=camera.rtsp_password,
        model=camera.model,
    )


def build_orbweb_command_bindings(
    cameras: tuple[HubbleCloudCamera, ...],
    local_specs: tuple[HubbleLocalCameraSpec, ...],
) -> tuple[HubbleOrbwebCommandBinding, ...]:
    """Build local command routes only for credentialed 3667 cameras."""
    local_by_mac = {
        normalize_mac(spec.cloud_mac or ""): spec
        for spec in local_specs
        if normalize_mac(spec.cloud_mac or "")
    }
    local_by_registration_id = {
        spec.cloud_registration_id: spec
        for spec in local_specs
        if spec.cloud_registration_id is not None
    }
    bindings: list[HubbleOrbwebCommandBinding] = []
    for camera in cameras:
        if (
            camera.model_code != "3667"
            or camera.orbweb_sid is None
            or camera.orbweb_password is None
        ):
            continue
        spec = local_by_registration_id.get(camera.registration_id) or local_by_mac.get(
            normalize_mac(camera.mac_address or "")
        )
        if spec is not None and spec.cloud_registration_id not in (
            None,
            camera.registration_id,
        ):
            # A MAC match must not override an explicit camera association.
            spec = None
        key = spec.host if spec is not None else f"cloud:{camera.registration_id}"
        bindings.append(
            HubbleOrbwebCommandBinding(
                registration_id=camera.registration_id,
                key=key,
                route_host=spec.host if spec is not None else None,
                target_id=camera.orbweb_sid,
                auth_password=camera.orbweb_password,
            )
        )
    return tuple(bindings)


def reconcile_orbweb_command_bindings(
    streams: tuple[HubbleOrbwebStreamBinding, ...],
    commands: tuple[HubbleOrbwebCommandBinding, ...],
) -> tuple[tuple[HubbleOrbwebCommandBinding, ...], frozenset[str]]:
    """Reject commands whose transport would overwrite another camera's route."""
    streams_by_key = {binding.key: binding for binding in streams}
    accepted: dict[str, HubbleOrbwebCommandBinding] = {}
    conflicts: set[str] = set()
    for command in commands:
        stream = streams_by_key.get(command.key)
        if stream is not None and (
            stream.registration_id != command.registration_id
            or stream.target_id != command.target_id
            or stream.auth_password != command.auth_password
            or stream.route_host != command.route_host
            or stream.auth_account is not None
        ):
            conflicts.add(command.key)
            continue
        prior = accepted.setdefault(command.key, command)
        if prior != command:
            conflicts.add(command.key)
    return (
        tuple(binding for key, binding in accepted.items() if key not in conflicts),
        frozenset(conflicts),
    )


def build_orbweb_stream_bindings(
    cloud_cameras: tuple[HubbleCloudCamera, ...],
    local_specs: tuple[HubbleLocalCameraSpec, ...],
    local_macs: Mapping[str, str | None],
    direct_hosts: Collection[str],
) -> tuple[HubbleOrbwebStreamBinding, ...]:
    """Build Orbweb streams, including cloud-only cameras without a LAN MAC."""
    cloud_by_mac = {
        normalize_mac(camera.mac_address or ""): camera
        for camera in cloud_cameras
        if camera.has_orbweb_credentials and normalize_mac(camera.mac_address or "")
    }
    cloud_by_registration_id = {
        camera.registration_id: camera for camera in cloud_cameras
    }
    direct_registration_ids: set[str] = set()
    direct_macs: set[str] = set()
    represented_registration_ids: set[str] = set()
    bindings: list[HubbleOrbwebStreamBinding] = []

    for spec in local_specs:
        camera_mac = normalize_mac(spec.cloud_mac or local_macs.get(spec.host) or "")
        if spec.host in direct_hosts:
            if spec.cloud_registration_id is not None:
                direct_registration_ids.add(spec.cloud_registration_id)
            elif camera_mac:
                direct_macs.add(camera_mac)
        camera = (
            cloud_by_registration_id.get(spec.cloud_registration_id)
            if spec.cloud_registration_id is not None
            else cloud_by_mac.get(camera_mac)
        )
        if camera is None or camera.registration_id in represented_registration_ids:
            continue
        represented_registration_ids.add(camera.registration_id)
        if spec.host in direct_hosts:
            continue
        if camera.orbweb_sid is None or camera.orbweb_password is None:
            continue
        device_identifier = (
            f"cloud:{camera.registration_id}"
            if camera.model_code == "3667"
            else f"camera:{spec.host}"
        )
        bindings.append(
            HubbleOrbwebStreamBinding(
                key=spec.host,
                name=spec.name,
                unique_id=(
                    f"{device_identifier}:camera"
                    if camera.model_code == "3667"
                    else f"{spec.host}:camera"
                ),
                device_identifier=device_identifier,
                route_host=spec.host,
                target_id=camera.orbweb_sid,
                auth_password=camera.orbweb_password,
                registration_id=camera.registration_id,
            )
        )

    for camera in cloud_cameras:
        if (
            not camera.has_orbweb_credentials
            or camera.registration_id in represented_registration_ids
            or camera.orbweb_sid is None
            or camera.orbweb_password is None
        ):
            continue
        key = f"cloud:{camera.registration_id}"
        bindings.append(
            HubbleOrbwebStreamBinding(
                key=key,
                name=camera.name,
                unique_id=f"{key}:camera",
                device_identifier=key,
                route_host=None,
                target_id=camera.orbweb_sid,
                auth_password=camera.orbweb_password,
                registration_id=camera.registration_id,
            )
        )

    without_video = sum(
        not camera.has_orbweb_credentials
        and camera.registration_id not in direct_registration_ids
        and normalize_mac(camera.mac_address or "") not in direct_macs
        for camera in cloud_cameras
    )
    if without_video:
        _LOGGER.warning(
            "Hubble cloud discovery found %d camera(s) with no supported video route "
            "(no direct RTSP and missing Orbweb credentials)",
            without_video,
        )
    return tuple(bindings)

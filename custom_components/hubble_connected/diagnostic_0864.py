"""Bounded, opt-in read-only diagnostic for account-listed 0864 cameras."""

from __future__ import annotations

import asyncio
import math
import re
from contextlib import suppress
from time import monotonic
from uuid import uuid4

from .cloud import HubbleCloudError
from .const import (
    DIRECT_RTSP_PASSWORD,
    DIRECT_RTSP_PATH,
    DIRECT_RTSP_PORT,
    DIRECT_RTSP_USERNAME,
)
from .identity import device_identifier, normalize_hardware_mac
from .local import HubbleLocalProtocolError, parse_int_value, parse_temperature
from .rtsp import HubbleRtspEndpoint, HubbleRtspError, async_probe_rtsp
from .runtime_diagnostics import safe_firmware

BUILD = "0864-diagnostic-01"
PORTS = (80, 8080)
GETTERS = (
    ("temperature", "value_temperature", -50, 100),
    ("wifi_strength", "get_wifi_strength", 0, 100),
    ("video_bitrate", "get_video_bitrate", 0, 100_000),
    ("brightness", "get_brightness", 0, 255),
    ("contrast", "get_contrast", 0, 255),
    ("night_vision", "get_night_vision", 0, 2),
    ("image_flip", "value_flipup", 0, 1),
)
CLOUD_BOUNDS = {name: (lo, hi) for name, _, lo, hi in GETTERS[:3]}
HTTP_LIMIT = 16 * 1024
TOTAL_TIMEOUT = 90
HTTP_TIMEOUT = 3
CLOUD_TIMEOUT = 7


def select_camera(runtime, identifiers):
    """Select exactly one canonical, non-conflicting account-listed 0864."""
    identity = runtime.identity
    matches = []
    for camera in runtime.cloud_cameras:
        route = f"cloud:{camera.registration_id}"
        if (
            camera.model_code != "0864"
            or camera.discovery_source not in {"owned", "subscription"}
            or route in identity.blocked
            or route in identity.conflicted
        ):
            continue
        prefix = identity.prefix(route)
        if device_identifier(prefix) not in identifiers:
            continue
        if any(
            other.registration_id != camera.registration_id
            and identity.prefix(f"cloud:{other.registration_id}") == prefix
            for other in runtime.cloud_cameras
        ):
            continue
        matches.append(camera)
    return matches[0] if len(matches) == 1 else None


def select_routes(runtime, camera):
    """Use only existing bindings with a unique camera identity."""
    identity = runtime.identity
    route = f"cloud:{camera.registration_id}"
    mac = normalize_hardware_mac(camera.mac_address)
    specs = [
        spec
        for spec in runtime.local_camera_specs
        if mac
        and not spec.identity_conflict
        and spec.host not in identity.blocked
        and spec.host not in identity.conflicted
        and identity.prefix(spec.host) == identity.prefix(route)
        and normalize_hardware_mac(spec.verified_mac or spec.cloud_mac) == mac
    ]
    streams = [
        binding
        for binding in runtime.orbweb_streams
        if camera.has_orbweb_credentials
        and binding.registration_id == camera.registration_id
        and binding.target_id == camera.orbweb_sid
        and binding.key not in identity.blocked
        and binding.key not in identity.conflicted
        and identity.prefix(binding.key) == identity.prefix(route)
    ]
    unique_sid = (
        sum(other.orbweb_sid == camera.orbweb_sid for other in runtime.cloud_cameras)
        == 1
    )
    return (
        specs[0] if len(specs) == 1 else None,
        streams[0] if len(streams) == 1 and unique_sid else None,
    )


def parse_http(raw):
    """Return only validated HTTP status and a bounded body, never raw logs."""
    header, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return None, None
    match = re.fullmatch(
        rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", header.split(b"\r\n", 1)[0]
    )
    if not match:
        return None, None
    status = int(match[1])
    lengths = re.findall(rb"(?im)^content-length:\s*(\d+)\s*$", header)
    if len(lengths) > 1 or (
        lengths and (len(lengths[0]) > 8 or int(lengths[0]) != len(body))
    ):
        return status, None
    if re.search(rb"(?im)^transfer-encoding:", header):
        return status, None
    try:
        return status, body.decode("utf-8").strip()
    except UnicodeDecodeError:
        return status, None


async def read_http(host, port, command, *, proxy=False):
    """Fixed getter only; distinguish proxy connection from remote TCP evidence."""
    if command not in {getter[1] for getter in GETTERS}:
        raise ValueError("Not an approved read-only getter")
    result = {"connection": "not_established", "status": "unknown"}
    writer = None
    try:
        async with asyncio.timeout(HTTP_TIMEOUT):
            reader, writer = await asyncio.open_connection(host, port, limit=HTTP_LIMIT)
            result["connection"] = "proxy_connected" if proxy else "tcp_connected"
            # No redirects, cookies, authentication, arbitrary URL or setter.
            request = (
                f"GET /?action=command&command={command} HTTP/1.1\r\n"
                f"Host: {'camera' if proxy else host + ':' + str(port)}\r\n"
                "Accept: text/plain\r\nConnection: close\r\n\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()
            raw = bytearray()
            while chunk := await reader.read(2048):
                raw.extend(chunk)
                if len(raw) > HTTP_LIMIT:
                    result["status"] = "response_too_large"
                    return result
            status, body = parse_http(bytes(raw))
            if status is None:
                result["status"] = "invalid_http"
            else:
                result["http_status"] = status
                result["status"] = "http_response"
                if status == 200 and body is not None:
                    _, _, lo, hi = next(g for g in GETTERS if g[1] == command)
                    try:
                        value = (
                            parse_temperature(body)
                            if command == "value_temperature"
                            else parse_int_value(command, body, lo, hi)
                        )
                    except (HubbleLocalProtocolError, ValueError):
                        result["status"] = "unrecognized_getter"
                    else:
                        result.update(status="readable", value=value)
    except TimeoutError:
        result["status"] = "timeout"
    except ConnectionRefusedError:
        result["status"] = "connection_refused"
    except OSError:
        result["status"] = "transport_error"
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(0.5):
                    await writer.wait_closed()
    return result


async def run_diagnostic(runtime, camera, verify_lan, report):
    """Run fixed reads sequentially within one overall deadline."""
    spec, binding = select_routes(runtime, camera)
    pool = runtime.orbweb_mappings
    session = runtime.diagnostic_cloud_session
    client = runtime.diagnostic_cloud_client
    report["cloud_profile"] = (
        session.profile
        if session and session.profile in {"hubble", "hubble_partner"}
        else "unknown"
    )
    report["firmware"] = safe_firmware(camera.firmware_version)
    report["model"] = "0864"
    report["cloud"] = {}
    report["http"] = {}
    report["rtsp"] = {}
    report["operation_count"] = 0
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            # Inventory detail and three known cloud getters; no setting writes.
            if client is not None and session is not None:
                for name, getter in (
                    ("inventory", client.async_get_camera),
                    ("temperature", client.async_get_temperature),
                    ("wifi_strength", client.async_get_wifi_strength),
                    ("video_bitrate", client.async_get_video_bitrate),
                ):
                    report["operation_count"] += 1
                    try:
                        async with asyncio.timeout(CLOUD_TIMEOUT):
                            value = await getter(session, camera.registration_id)
                        if name == "inventory":
                            result = {
                                "status": "readable",
                                "available": value.is_available
                                if isinstance(value.is_available, bool)
                                else None,
                                "has_orbweb_credentials": value.has_orbweb_credentials,
                                "firmware": safe_firmware(value.firmware_version),
                                "advertised": sorted(
                                    set(value.settings)
                                    & {"brightness", "contrast", "pan", "zoom"}
                                ),
                            }
                        elif (
                            type(value) in (int, float)
                            and math.isfinite(value)
                            and CLOUD_BOUNDS[name][0] <= value <= CLOUD_BOUNDS[name][1]
                        ):
                            result = {"status": "readable", "value": value}
                        else:
                            result = {"status": "unrecognized_getter"}
                    except TimeoutError:
                        result = {"status": "timeout"}
                    except HubbleCloudError:
                        result = {"status": "cloud_error"}
                    report["cloud"][name] = result
            else:
                report["cloud"]["status"] = "no_session"

            for transport in ("lan", "orbweb"):
                for port in PORTS:
                    route_report = report["http"][f"{transport}:{port}"] = {}
                    if transport == "lan":
                        if spec is None or not await verify_lan(spec, camera):
                            route_report["status"] = "no_verified_lan_route"
                            continue
                        host, local_port = spec.host, port
                    else:
                        if (
                            binding is None
                            or pool is None
                            or binding.key not in pool.hosts
                        ):
                            route_report["status"] = "no_verified_orbweb_route"
                            continue
                        try:
                            async with asyncio.timeout(HTTP_TIMEOUT):
                                stable = await pool.async_get_stable_mapping(
                                    binding.key, port
                                )
                            host, local_port = stable.host, stable.port
                        except (TimeoutError, OSError, RuntimeError, KeyError):
                            route_report["status"] = "mapping_unavailable"
                            continue
                    for name, command, _, _ in GETTERS:
                        if transport == "lan" and not await verify_lan(spec, camera):
                            route_report["status"] = "lan_identity_changed"
                            break
                        report["operation_count"] += 1
                        reading = await read_http(
                            host, local_port, command, proxy=transport == "orbweb"
                        )
                        route_report[name] = reading
                        if reading.get("http_status") in {
                            401,
                            403,
                            429,
                            503,
                        } or reading["status"] in {
                            "connection_refused",
                            "transport_error",
                            "timeout",
                            "invalid_http",
                            "response_too_large",
                        }:
                            route_report["status"] = reading["status"]
                            break
                    else:
                        route_report["status"] = "completed"

            # OPTIONS only: cannot establish whether media playback is stable.
            for transport in ("lan", "orbweb"):
                if transport == "lan":
                    if spec is None or not await verify_lan(spec, camera):
                        report["rtsp"][transport] = "no_verified_lan_route"
                        continue
                    endpoint = runtime.direct_rtsp_endpoints.get(
                        spec.host
                    ) or HubbleRtspEndpoint(
                        spec.host,
                        DIRECT_RTSP_PORT,
                        DIRECT_RTSP_PATH,
                        DIRECT_RTSP_USERNAME,
                        DIRECT_RTSP_PASSWORD,
                    )
                else:
                    if binding is None or pool is None or binding.key not in pool.hosts:
                        report["rtsp"][transport] = "no_verified_orbweb_route"
                        continue
                    try:
                        async with asyncio.timeout(HTTP_TIMEOUT):
                            stable = await pool.async_get_stable_mapping(
                                binding.key, binding.rtsp_port
                            )
                        endpoint = HubbleRtspEndpoint(
                            stable.host,
                            stable.port,
                            binding.rtsp_path,
                            binding.rtsp_username,
                            binding.rtsp_password,
                        )
                    except (TimeoutError, OSError, RuntimeError, KeyError):
                        report["rtsp"][transport] = "mapping_unavailable"
                        continue
                report["operation_count"] += 1
                try:
                    await async_probe_rtsp(endpoint, timeout=HTTP_TIMEOUT)
                    report["rtsp"][transport] = "options_responded"
                except HubbleRtspError as err:
                    report["rtsp"][transport] = type(err).__name__
            report["outcome"] = "complete"
    except TimeoutError:
        report["outcome"] = "deadline"
    return report


class DiagnosticStore:
    """One active run per entry, bounded reports and a cooldown."""

    def __init__(self):
        self.reports = {}
        self.task = None
        self.last_started = -TOTAL_TIMEOUT

    async def run(self, runtime, camera, verify_lan):
        if self.task is not None or monotonic() - self.last_started < 60:
            raise RuntimeError("Diagnostic busy or cooling down")
        self.last_started = monotonic()
        alias = runtime.camera_aliases[f"cloud:{camera.registration_id}"]
        report = {"build": BUILD, "camera_alias": alias, "session": uuid4().hex[:12]}
        self.task = asyncio.create_task(
            run_diagnostic(runtime, camera, verify_lan, report)
        )
        try:
            await self.task
        except asyncio.CancelledError:
            raise
        finally:
            self.task = None
        self.reports[alias] = report
        # Do not retain unbounded historical reports.
        while len(self.reports) > 16:
            self.reports.pop(next(iter(self.reports)))
        return report

    async def cancel(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

"""Hubble commands carried by an authenticated Orbweb LAN mapping."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from urllib.parse import quote

from ..const import NIGHT_VISION_OPTIONS, ORBWEB_3667_BITRATE_OPTIONS
from ..local import HubbleLocalProtocolError, parse_int_value, parse_temperature
from .pool import OrbwebLanMappingPool, OrbwebStablePort
from .port_mapping import OrbwebPortMapping

ORBWEB_COMMAND_REMOTE_PORT = 80
MAX_HTTP_RESPONSE_SIZE = 64 * 1024
DEFAULT_MAPPING_TIMEOUT = 35.0


class HubbleOrbwebCommandError(Exception):
    """Base error for the command service transported over Orbweb."""


class HubbleOrbwebCommandCannotConnect(HubbleOrbwebCommandError):
    """The mapped camera command service could not be reached."""


class HubbleOrbwebCommandProtocolError(HubbleOrbwebCommandError):
    """The mapped camera command service returned an invalid response."""


class HubbleOrbwebCommandClient:
    """Query the 3667 HTTP command service through its encrypted LAN tunnel."""

    def __init__(self, mappings: OrbwebLanMappingPool, key: str) -> None:
        self._mappings = mappings
        self._key = key
        self._stable_port: OrbwebStablePort | None = None
        self._request_lock = asyncio.Lock()

    async def async_prepare(self, timeout: float = DEFAULT_MAPPING_TIMEOUT) -> None:
        """Establish or renew the authenticated multi-port mapping once."""
        try:
            async with asyncio.timeout(timeout):
                await self._mappings.async_get_mapping(self._key)
        except Exception as err:
            raise HubbleOrbwebCommandCannotConnect(type(err).__name__) from err

    async def async_get_temperature(self) -> float:
        """Read the camera temperature."""
        try:
            return parse_temperature(await self._async_command("value_temperature"))
        except (HubbleLocalProtocolError, ValueError) as err:
            raise HubbleOrbwebCommandProtocolError(str(err)) from err

    async def async_get_wifi_strength(self) -> int:
        """Read the camera-reported Wi-Fi quality percentage."""
        try:
            return parse_int_value(
                "get_wifi_strength",
                await self._async_command("get_wifi_strength"),
                0,
                100,
            )
        except (HubbleLocalProtocolError, ValueError) as err:
            raise HubbleOrbwebCommandProtocolError(str(err)) from err

    async def async_get_video_bitrate(self) -> int:
        """Read the active camera video bitrate in kbit/s."""
        try:
            return parse_int_value(
                "get_video_bitrate",
                await self._async_command("get_video_bitrate"),
                0,
                100_000,
            )
        except (HubbleLocalProtocolError, ValueError) as err:
            raise HubbleOrbwebCommandProtocolError(str(err)) from err

    async def async_get_brightness(self) -> int:
        """Read the camera image brightness without assuming a write range."""
        return await self._async_get_integer("get_brightness", 0, 255)

    async def async_get_contrast(self) -> int:
        """Read the camera image contrast without assuming a write range."""
        return await self._async_get_integer("get_contrast", 0, 255)

    async def async_get_night_vision(self) -> int:
        """Read the camera night-vision mode."""
        return await self._async_get_integer("get_night_vision", 0, 2)

    async def async_get_flipup(self) -> int:
        """Read the camera ceiling-mount image flip state."""
        return await self._async_get_integer("value_flipup", 0, 1)

    async def async_set_brightness(self, value: int) -> None:
        """Set the 3667 image brightness level used by the official app."""
        if not 1 <= value <= 8:
            raise HubbleOrbwebCommandProtocolError(
                f"Unsupported image brightness: {value}"
            )
        await self._async_set_integer("set_brightness", value)

    async def async_set_video_bitrate(self, value: int) -> None:
        """Set one of the four bitrates exposed for Orbweb 3667 cameras."""
        if value not in ORBWEB_3667_BITRATE_OPTIONS:
            raise HubbleOrbwebCommandProtocolError(
                f"Unsupported video bitrate: {value}"
            )
        await self._async_set_integer("set_video_bitrate", value)

    async def async_set_night_vision(self, value: int) -> None:
        """Set night vision: 0 auto, 1 on, or 2 off."""
        if value not in NIGHT_VISION_OPTIONS:
            raise HubbleOrbwebCommandProtocolError(
                f"Unsupported night vision mode: {value}"
            )
        await self._async_set_integer("set_night_vision", value)

    async def async_set_flipup(self, enabled: bool) -> None:
        """Enable or disable the ceiling-mount vertical image flip."""
        await self._async_set_integer("set_flipup", int(enabled))

    async def _async_set_integer(self, command: str, value: int) -> None:
        response = await self._async_command(command, value=str(value))
        result = _parse_setter_result(command, response)
        if result != 0:
            raise HubbleOrbwebCommandProtocolError(
                f"Camera rejected {command} with result {result}"
            )

    async def _async_get_integer(
        self,
        command: str,
        minimum: int,
        maximum: int,
    ) -> int:
        try:
            return parse_int_value(
                command,
                await self._async_command(command),
                minimum,
                maximum,
            )
        except (HubbleLocalProtocolError, ValueError) as err:
            raise HubbleOrbwebCommandProtocolError(str(err)) from err

    async def _async_command(
        self,
        command: str,
        timeout: float = 5.0,
        value: str | None = None,
    ) -> str:
        try:
            async with self._request_lock, asyncio.timeout(timeout):
                stable_port = await self._async_get_stable_port()
                return await self._async_http_command(
                    stable_port.host, stable_port.port, command, value
                )
        except HubbleOrbwebCommandProtocolError:
            raise
        except Exception as err:
            raise HubbleOrbwebCommandCannotConnect(type(err).__name__) from err

    async def async_read_idle_integer(self, getter: str) -> int:
        """Read one raw code on an authenticated mapping when media is idle."""

        async def read(mapping: OrbwebPortMapping) -> int:
            async with asyncio.timeout(5):
                body = await self._async_http_command(
                    mapping.host, mapping.local_port(ORBWEB_COMMAND_REMOTE_PORT), getter
                )
            return parse_int_value(getter, body)

        async with self._request_lock:
            return await self._mappings.async_with_idle_command(self._key, read)

    async def async_write_idle_setting(self, field: str, value: int) -> None:
        """Use only existing image setters, on the same media-idle transport."""
        commands = {
            "brightness": ("set_brightness", 1, 8),
            "night_vision_code": ("set_night_vision", 0, 2),
            "image_flip_code": ("set_flipup", 0, 1),
        }
        command, minimum, maximum = commands[field]
        if type(value) is not int or not minimum <= value <= maximum:
            raise HubbleOrbwebCommandProtocolError("Invalid setting value")

        async def write(mapping: OrbwebPortMapping) -> None:
            async with asyncio.timeout(5):
                response = await self._async_http_command(
                    mapping.host,
                    mapping.local_port(ORBWEB_COMMAND_REMOTE_PORT),
                    command,
                    str(value),
                )
            if _parse_setter_result(command, response) != 0:
                raise HubbleOrbwebCommandProtocolError("Setter rejected")

        async with self._request_lock:
            await self._mappings.async_with_idle_command(self._key, write)

    @staticmethod
    async def _async_http_command(
        host: str, port: int, command: str, value: str | None = None
    ) -> str:
        path = f"/?action=command&command={quote(command, safe='')}"
        if value is not None:
            path += f"&value={quote(value, safe='')}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            "Host: camera\r\n"
            "Accept: text/plain\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        reader, writer = await asyncio.open_connection(
            host,
            port,
        )
        try:
            writer.write(request)
            await writer.drain()
            chunks: list[bytes] = []
            response_size = 0
            while True:
                try:
                    chunk = await reader.read(16 * 1024)
                except ConnectionResetError:
                    if chunks:
                        break
                    raise
                if not chunk:
                    break
                response_size += len(chunk)
                if response_size > MAX_HTTP_RESPONSE_SIZE:
                    raise HubbleOrbwebCommandProtocolError(
                        "HTTP response exceeds the size limit"
                    )
                chunks.append(chunk)
            raw_response = b"".join(chunks)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

        header, separator, body = raw_response.partition(b"\r\n\r\n")
        if not separator:
            raise HubbleOrbwebCommandProtocolError("Incomplete HTTP response")
        status_line = header.split(b"\r\n", 1)[0]
        try:
            protocol, status, _reason = status_line.decode("ascii").split(" ", 2)
        except (UnicodeDecodeError, ValueError) as err:
            raise HubbleOrbwebCommandProtocolError("Invalid HTTP status line") from err
        if not protocol.startswith("HTTP/") or status != "200":
            raise HubbleOrbwebCommandProtocolError(f"Unexpected HTTP status {status}")
        try:
            return body.decode("utf-8").strip()
        except UnicodeDecodeError as err:
            raise HubbleOrbwebCommandProtocolError(
                "Command response is not UTF-8"
            ) from err

    async def _async_get_stable_port(self) -> OrbwebStablePort:
        stable_port = self._stable_port
        if stable_port is None or stable_port.is_closed:
            stable_port = await self._mappings.async_get_stable_mapping(
                self._key,
                ORBWEB_COMMAND_REMOTE_PORT,
            )
            self._stable_port = stable_port
        return stable_port


def _parse_setter_result(command: str, response: str) -> int:
    """Parse the two acknowledged response shapes used by Hubble firmware."""
    try:
        return parse_int_value(command, response, -999, 999)
    except HubbleLocalProtocolError as prefixed_error:
        try:
            payload = json.loads(response)
            value = payload.get("value") if isinstance(payload, dict) else None
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError
            return int(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            raise HubbleOrbwebCommandProtocolError(
                f"Unexpected {command} acknowledgement"
            ) from prefixed_error

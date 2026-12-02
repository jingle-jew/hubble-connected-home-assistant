"""Hubble commands carried by an authenticated Orbweb LAN mapping."""

from __future__ import annotations

import asyncio
import json

from ..const import NIGHT_VISION_OPTIONS, ORBWEB_3667_BITRATE_OPTIONS
from ..local import (
    CommandReply,
    HubbleLocalProtocolError,
    async_command_reply,
    parse_int_value,
    parse_temperature,
)
from .pool import OrbwebLanMappingPool, OrbwebStablePort

ORBWEB_COMMAND_REMOTE_PORT = 80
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
                reply = await async_command_reply(
                    stable_port.host, stable_port.port, "camera", command, value
                )
        except HubbleLocalProtocolError as err:
            raise HubbleOrbwebCommandProtocolError("Invalid HTTP reply") from err
        except Exception as err:
            raise HubbleOrbwebCommandCannotConnect(type(err).__name__) from err
        if reply.status != 200:
            raise HubbleOrbwebCommandProtocolError(
                f"Unexpected HTTP status {reply.status}"
            )
        return reply.body

    async def async_read_reply(self, getter: str, reserve) -> CommandReply:
        """Use a single command channel without the media reconnection policy."""

        async def read(mapping):
            reserve()
            async with asyncio.timeout(5):
                return await async_command_reply(
                    mapping.host,
                    mapping.local_port(ORBWEB_COMMAND_REMOTE_PORT),
                    "camera",
                    getter,
                )

        async with self._request_lock:
            return await self._mappings.async_probe_command(self._key, read)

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

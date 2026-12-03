"""Experimental read-only telemetry for the confirmed HubbleClub 7101 firmware."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .cloud import (
    HubbleCloudCamera,
    HubbleCloudClient,
    HubbleCloudError,
    HubbleCloudSession,
)
from .local import HubbleLocalProtocolError
from .orbweb.commands import HubbleOrbwebCommandClient, HubbleOrbwebCommandError
from .orbweb.pool import OrbwebLanMappingPool, OrbwebMediaBusy
from .orbweb.rendezvous import OrbwebRendezvousError
from .stream_bindings import HubbleOrbwebStreamBinding

_LOGGER = logging.getLogger(__name__)

CLOUD_SOURCE = "cloud_publish_command"
ORBWEB_SOURCE = "local_orbweb_http"
ORBWEB_GETTERS = {
    "brightness": "get_brightness",
    "night_vision_code": "get_night_vision",
    "image_flip_code": "value_flipup",
}
REFRESH_INTERVAL = 15
READ_SPACING = 10
POLL_INTERVAL = 5 * 60
MAX_BACKOFF = 30 * 60
VALUE_LIFETIME = 15 * 60
CLOUD_TIMEOUT = 25
ORBWEB_TIMEOUT = 35
MEDIA_RECHECK = 45

type ReadingKey = tuple[str, str]
type ReadingValue = float | int


def is_confirmed_7101(camera: HubbleCloudCamera) -> bool:
    """Match the model and firmware reported in issue #6."""
    return (
        camera.model_code == "7101"
        and camera.device_model_id == 15101
        and camera.firmware_version == "03.60.32"
    )


@dataclass(slots=True)
class _Reading:
    read: Callable[[], Awaitable[ReadingValue]]
    timeout: int
    next_due: float = 0
    valid_until: float = 0
    value: ReadingValue | None = None
    failures: int = 0
    status: str = "pending"


class Hubble7101ReadCoordinator(DataUpdateCoordinator[dict[ReadingKey, ReadingValue]]):
    """Schedule one getter at a time and track success or failure per reading."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        cloud: HubbleCloudClient,
        session: HubbleCloudSession,
        cameras: tuple[HubbleCloudCamera, ...],
        inventory: tuple[HubbleCloudCamera, ...],
        streams: tuple[HubbleOrbwebStreamBinding, ...],
        mappings: OrbwebLanMappingPool | None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Hubble 7101 readings",
            update_interval=timedelta(seconds=REFRESH_INTERVAL),
            always_update=False,
        )
        self.cameras = {camera.registration_id: camera for camera in cameras}
        self.data = {}
        self.sources: dict[ReadingKey, str] = {}
        self._readings: dict[ReadingKey, _Reading] = {}
        self._active: asyncio.Task | None = None
        self._next_read = 0.0
        sid_counts = Counter(camera.orbweb_sid for camera in inventory)
        streams_by_sid = {binding.target_id: binding for binding in streams}
        for camera in cameras:
            registration_id = camera.registration_id
            for field, read in (
                ("temperature", cloud.async_get_temperature),
                ("video_bitrate", cloud.async_get_video_bitrate),
            ):
                key = (registration_id, field)
                self.sources[key] = CLOUD_SOURCE
                self._readings[key] = _Reading(
                    partial(read, session, registration_id), CLOUD_TIMEOUT
                )

            # Use the exact mapping already assigned to this camera's Orbweb
            # video. A camera using direct RTSP has no such binding.
            stream = streams_by_sid.get(camera.orbweb_sid)
            if mappings is None or stream is None or sid_counts[stream.target_id] != 1:
                continue
            orbweb = HubbleOrbwebCommandClient(mappings, stream.key)
            for field, getter in ORBWEB_GETTERS.items():
                key = (registration_id, field)
                self.sources[key] = ORBWEB_SOURCE
                self._readings[key] = _Reading(
                    partial(orbweb.async_read_idle_integer, getter), ORBWEB_TIMEOUT
                )

    async def _async_update_data(self) -> dict[ReadingKey, ReadingValue]:
        now = monotonic()
        if now >= self._next_read:
            reading = min(self._readings.values(), key=lambda item: item.next_due)
            if now >= reading.next_due:
                self._active = asyncio.current_task()
                try:
                    await self._async_read(reading)
                finally:
                    self._active = None
                    self._next_read = monotonic() + READ_SPACING

        now = monotonic()
        return {
            key: reading.value
            for key, reading in self._readings.items()
            if reading.value is not None and now < reading.valid_until
        }

    async def _async_read(self, reading: _Reading) -> None:
        try:
            async with asyncio.timeout(reading.timeout):
                value = await reading.read()
                if value is None:
                    raise HubbleLocalProtocolError("Empty reading")
        except OrbwebMediaBusy:
            reading.status = "deferred_for_video"
            delay = MEDIA_RECHECK
        except (
            EOFError,
            TimeoutError,
            HubbleCloudError,
            HubbleLocalProtocolError,
            HubbleOrbwebCommandError,
            OSError,
            OrbwebRendezvousError,
            ValueError,
        ):
            reading.status = "read_failed"
            reading.value = None
            reading.failures = min(reading.failures + 1, 4)
            delay = min(POLL_INTERVAL * 2 ** (reading.failures - 1), MAX_BACKOFF)
        else:
            reading.status = "received"
            reading.value = value
            reading.valid_until = monotonic() + VALUE_LIFETIME
            reading.failures = 0
            delay = POLL_INTERVAL
        reading.next_due = monotonic() + delay

    async def async_shutdown(self) -> None:
        """Stop scheduling and cancel the active getter before closing its pool."""
        await super().async_shutdown()
        if (task := self._active) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def diagnostics(self) -> list[dict]:
        """Report only getter sources, statuses and current values."""
        return [
            {
                "camera_index": index,
                "readings": {
                    field: {
                        "source": source,
                        "status": self._readings[(camera_id, field)].status,
                        "value": self.data.get((camera_id, field)),
                    }
                    for (camera_id, field), source in self.sources.items()
                    if camera_id == registration_id
                },
            }
            for index, registration_id in enumerate(self.cameras, start=1)
        ]

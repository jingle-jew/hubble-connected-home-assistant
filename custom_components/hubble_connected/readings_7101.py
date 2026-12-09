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
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.unit_conversion import TemperatureConverter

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
from .validation_7101 import (
    BUILD,
    FIELDS,
    WRITE_RANGES,
    async_validate_setting,
    reason,
    valid_value,
)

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
        self.sensor_ids: dict[ReadingKey, str] = {}
        self.validation_report: dict | None = None
        self._orbweb_clients: dict[str, HubbleOrbwebCommandClient] = {}
        self._validation: asyncio.Task | None = None
        self._validation_stop = asyncio.Event()
        self._closing = False
        self._read_lock = asyncio.Lock()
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
            self._orbweb_clients[registration_id] = orbweb
            for field, getter in ORBWEB_GETTERS.items():
                key = (registration_id, field)
                self.sources[key] = ORBWEB_SOURCE
                self._readings[key] = _Reading(
                    partial(orbweb.async_read_idle_integer, getter), ORBWEB_TIMEOUT
                )

    async def _async_update_data(self) -> dict[ReadingKey, ReadingValue]:
        async with self._read_lock:
            if self._closing:
                return self.data
            return await self._async_scheduled_read()

    async def _async_scheduled_read(self) -> dict[ReadingKey, ReadingValue]:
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

    async def async_validate(
        self, registration_id: str, *, allow_writes: bool, live_closed: bool
    ) -> dict:
        """Serialize one diagnostic; let restoration finish on cancellation."""
        if (
            self._closing
            or self._validation is not None
            or registration_id not in self.cameras
        ):
            raise HomeAssistantError(
                "Camera validation unavailable or already running."
            )
        self._validation_stop.clear()
        task = asyncio.create_task(
            self._async_validate(registration_id, allow_writes, live_closed)
        )
        self._validation = task
        task.add_done_callback(lambda _: setattr(self, "_validation", None))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self._validation_stop.set()
            await asyncio.shield(task)
            raise

    async def _async_validate(
        self, registration_id: str, allow_writes: bool, live_closed: bool
    ) -> dict:
        report = {
            "build": BUILD,
            "model": "7101",
            "firmware": "03.60.32",
            "writes_requested": allow_writes,
            "live_closed_confirmed": live_closed,
            "readings": {},
            "writes": {},
        }
        async with self._read_lock:
            for field in FIELDS:
                key = (registration_id, field)
                if self._validation_stop.is_set():
                    item = {
                        "source": self.sources.get(key),
                        "read": "not_tested",
                        "reason": "validation_cancelled",
                        "entity": self._validation_entity_state(key, None),
                    }
                else:
                    item = await self._async_validate_reading(key)
                report["readings"][field] = item

            client = self._orbweb_clients.get(registration_id)
            stop = False
            for field in WRITE_RANGES:
                skip = (
                    "not_authorized"
                    if not allow_writes
                    else "live_not_confirmed_closed"
                    if not live_closed
                    else "previous_restoration_unconfirmed"
                    if stop
                    else "validation_cancelled"
                    if self._validation_stop.is_set()
                    else "no_authenticated_orbweb_route"
                    if client is None
                    else None
                )
                if skip:
                    result = {
                        "result": "not_tested",
                        "reason": skip,
                        "restoration": "not_required",
                    }
                else:
                    result = await async_validate_setting(
                        field,
                        self._readings[(registration_id, field)].read,
                        partial(client.async_write_idle_setting, field),
                        cancel_requested=self._validation_stop.is_set,
                    )
                    stop = result["restoration"] == "unconfirmed"
                    if stop:
                        report["manual_check"] = (
                            "Check the reported setting and initial value "
                            "in the Hubble app."
                        )
                        key = (registration_id, field)
                        reading = self._readings[key]
                        reading.value = None
                        reading.valid_until = 0
                        reading.next_due = monotonic()
                        reading.status = "restoration_unconfirmed"
                        self.async_set_updated_data(
                            {k: v for k, v in self.data.items() if k != key}
                        )
                report["writes"][field] = result
        self.validation_report = report
        return report

    async def _async_validate_reading(self, key: ReadingKey) -> dict:
        """A fresh getter must return a valid value, not merely an HTTP success."""
        field = key[1]
        reading = self._readings.get(key)
        item = {"source": self.sources.get(key), "read": "not_tested"}
        if reading is None:
            item["reason"] = "no_route"
        else:
            cached = self.data.get(key)
            if monotonic() >= reading.valid_until or not valid_value(field, cached):
                cached = None
            try:
                async with asyncio.timeout(reading.timeout):
                    value = await reading.read()
                    if not valid_value(field, value):
                        raise ValueError
            except Exception as error:
                item.update(read="failed", reason=reason(error))
                if cached is not None:
                    item.update(read="cached", value=cached)
            else:
                reading.value = value
                reading.valid_until = monotonic() + VALUE_LIFETIME
                reading.next_due = monotonic() + POLL_INTERVAL
                reading.failures = 0
                reading.status = "received"
                self.async_set_updated_data({**self.data, key: value})
                item.update(read="fresh", value=value)
        item["entity"] = self._validation_entity_state(key, item.get("value"))
        return item

    def _validation_entity_state(
        self, key: ReadingKey, value: ReadingValue | None
    ) -> str:
        unique_id = self.sensor_ids.get(key)
        entity_id = (
            er.async_get(self.hass).async_get_entity_id(
                "sensor", "hubble_connected", unique_id
            )
            if unique_id is not None
            else None
        )
        if entity_id is None:
            return "absent"
        state = self.hass.states.get(entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return "unavailable"
        if value is None:
            return "present_unverified"
        try:
            displayed = float(state.state)
            if key[1] == "temperature":
                unit = state.attributes.get("unit_of_measurement")
                value = TemperatureConverter.convert(value, "°C", unit)
            if abs(displayed - value) <= (0.11 if key[1] == "temperature" else 0):
                return "matches"
        except (HomeAssistantError, TypeError, ValueError):
            pass
        return "mismatch"

    async def async_shutdown(self) -> None:
        """Stop scheduling and cancel the active getter before closing its pool."""
        self._closing = True
        self._validation_stop.set()
        await super().async_shutdown()
        if (task := self._active) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._validation is not None:
            await asyncio.shield(self._validation)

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

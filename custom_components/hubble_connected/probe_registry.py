"""Reviewed read-only commands, value domains and diagnostic field names."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .local import parse_command_value, parse_temperature

TRANSPORTS = ("cloud_inventory", "orbweb_lan_http", "lan_http", "cloud_jobs")
BUILD = "issue-6-passive-01"
PROBE_VERSION = 1


@dataclass(frozen=True, slots=True)
class Getter:
    capability: str
    command: str
    bounds: tuple[int, int] | None = None
    unit: str | None = None
    orbweb: bool = False
    cloud_method: str | None = None


GETTERS = (
    Getter(
        "temperature",
        "value_temperature",
        (-50, 100),
        "°C",
        True,
        "async_get_temperature",
    ),
    Getter(
        "wifi_strength",
        "get_wifi_strength",
        (0, 100),
        "%",
        True,
        "async_get_wifi_strength",
    ),
    Getter(
        "video_bitrate",
        "get_video_bitrate",
        (0, 100000),
        "kbit/s",
        True,
        "async_get_video_bitrate",
    ),
    Getter("brightness", "get_brightness", (0, 255), orbweb=True),
    Getter("contrast", "get_contrast", (0, 255), orbweb=True),
    Getter("night_vision", "get_night_vision", (0, 2), orbweb=True),
    Getter("ceiling_mount", "value_flipup", (0, 1), orbweb=True),
    Getter("wifi_connection_state", "get_wifi_connection_state"),
    Getter("indicator_led", "get_blink_led", (0, 1)),
    Getter("firmware_version", "get_version"),
    Getter("default_version", "get_default_version"),
    Getter("model", "get_model"),
    Getter("soc_version", "get_soc_version"),
    Getter("resolution", "get_resolution"),
    Getter("speaker_volume", "get_spk_volume", (0, 255)),
    Getter("motion_area", "get_motion_area"),
)
FIELDS = frozenset(g.capability for g in GETTERS) | {
    "humidity",
    "rssi",
    "ambient_light",
    "sound_detection",
    "sound_level",
    "motion_detection",
    "online",
    "status",
    "is_available",
    "saturation",
    "pan",
    "tilt",
    "zoom",
    "microphone",
    "lullabies",
    "network_strength",
    "temperature_unit",
    "device_model_id",
    "connection_status",
    "motion_sensitivity",
    "sound_sensitivity",
}
STRUCTURE = FIELDS | {
    "device",
    "devices",
    "device_status",
    "device_capabilities",
    "capabilities",
    "device_settings",
    "settings",
    "hardware",
    "environment",
    "telemetry",
    "links",
    "href",
    "url",
    "endpoint",
    "method",
    "key",
    "value",
    "min",
    "max",
    "step",
    "minimum",
    "maximum",
    "modes",
    "options",
    "unit",
    "type",
    "enabled",
    "id",
    "name",
    "registration_id",
    "snaps_url",
    "orbweb",
    "mac_address",
    "serial_number",
    "password",
    "sid",
    "remote_ip",
    "time_zone",
    "updated_at",
}
ENUMS = {
    "auto",
    "on",
    "off",
    "online",
    "offline",
    "connected",
    "disconnected",
    "enabled",
    "disabled",
    "connecting",
    "unknown",
    "low",
    "medium",
    "high",
    "c",
    "f",
    "celsius",
    "fahrenheit",
    "true",
    "false",
    "night",
    "day",
}
PRIVATE = {
    "id",
    "name",
    "registration_id",
    "snaps_url",
    "orbweb",
    "mac_address",
    "serial_number",
    "password",
    "sid",
    "remote_ip",
    "time_zone",
    "updated_at",
}


def safe_version(value):
    return (
        value
        if isinstance(value, str)
        and re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){1,2}", value)
        else None
    )


def safe_value(name, value):
    """Return only bounded scalar values of an expected kind."""
    if name in {"firmware_version", "default_version", "soc_version"}:
        return safe_version(value)
    if name == "model":
        return (
            value
            if isinstance(value, str) and re.fullmatch(r"[0-9]{4}", value)
            else None
        )
    if name == "resolution":
        return (
            value
            if isinstance(value, str)
            and re.fullmatch(
                r"[0-9]{2,4}x[0-9]{2,4}|(?:QVGA|VGA|HD|FHD)|[0-9]|[0-9]{3,4}p(?:_[0-9]{1,3})?",
                value,
                re.I,
            )
            else None
        )
    choices = {
        "status": {"online", "offline", "unknown", "connected", "disconnected"},
        "connection_status": {
            "online",
            "offline",
            "connected",
            "disconnected",
            "connecting",
        },
        "wifi_connection_state": {"connected", "disconnected", "connecting"},
        "temperature_unit": {"c", "f", "celsius", "fahrenheit"},
    }.get(name)
    if choices is not None:
        return (
            value.lower()
            if isinstance(value, str) and value.lower() in choices
            else None
        )
    if isinstance(value, bool):
        return (
            value
            if name
            in {
                "is_available",
                "online",
                "motion_detection",
                "sound_detection",
                "microphone",
                "indicator_led",
            }
            else None
        )
    if name == "device_model_id":
        return value if type(value) is int and 0 <= value <= 999999 else None
    bounds = next((g.bounds for g in GETTERS if g.capability == name), None)
    bounds = bounds or {
        "network_strength": (-150, 100),
        "humidity": (0, 100),
        "rssi": (-150, 0),
        "motion_area": (0, 255),
        "ambient_light": (0, 100000),
        "sound_level": (0, 200),
    }.get(name)
    if bounds is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,6}(?:\.[0-9]{1,4})?", value):
        value = float(value) if "." in value else int(value)
    if (
        type(value) not in {float, int}
        or not bounds[0] <= value <= bounds[1]
        or not math.isfinite(value)
    ):
        return None
    return value


def read_value(getter, body):
    if getter.capability == "temperature":
        return parse_temperature(body)
    value = parse_command_value(getter.command, body)
    if getter.bounds and not re.fullmatch(r"-?[0-9]{1,6}", value):
        return None
    return safe_value(getter.capability, value)

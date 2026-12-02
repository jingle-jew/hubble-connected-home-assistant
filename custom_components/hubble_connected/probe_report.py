"""Project camera data into a bounded report before it reaches logs or diagnostics."""

from __future__ import annotations

import json
import re
from itertools import islice
from urllib.parse import urlsplit
from uuid import uuid4

from .probe_registry import ENUMS, FIELDS, PRIVATE, STRUCTURE, safe_value


def new_camera_alias() -> str:
    return f"CAM-{uuid4().hex[:10]}"


def kind(value):
    return {
        dict: "object",
        list: "array",
        str: "string",
        bool: "boolean",
        int: "integer",
        float: "number",
        type(None): "null",
    }.get(type(value), "unknown")


def reference(value):
    """Keep only reviewed path segments from a vendor reference."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(value)
        if url.scheme and not url.netloc:
            return None
        if url.netloc and (
            url.scheme != "https"
            or url.hostname != "api.hubble.in"
            or url.username
            or url.password
        ):
            return None
    except ValueError:
        return None
    parts = url.path.strip("/").split("/")
    if len(parts) > 8 or not re.fullmatch(r"v[1-9][0-9]?", parts[0]):
        return None
    known = {
        "devices",
        "jobs",
        "own",
        "subscriptions",
        "settings",
        "status",
        "capabilities",
        "sensors",
        "telemetry",
        "controls",
        "commands",
        "environment",
        "hardware",
        "features",
        "events",
    }
    return "/" + "/".join(
        [
            parts[0],
            *[
                part if part.removesuffix(".json") in known else "{opaque}"
                for part in parts[1:]
            ],
        ]
    )


class Schema:
    """Maintain consistent private key aliases within one discovery."""

    def __init__(self):
        self.aliases = {}

    def key(self, key):
        if key in STRUCTURE:
            return key
        # Expose only technical terms from a finite vocabulary, even in new keys.
        terms = key.split("_", 5)
        vocabulary = {
            "ambient",
            "audio",
            "bitrate",
            "camera",
            "connection",
            "detection",
            "device",
            "enabled",
            "event",
            "firmware",
            "humidity",
            "image",
            "infrared",
            "level",
            "light",
            "max",
            "min",
            "mode",
            "motion",
            "network",
            "night",
            "noise",
            "percent",
            "rssi",
            "sensor",
            "sensitivity",
            "signal",
            "sound",
            "status",
            "strength",
            "temperature",
            "unit",
            "value",
            "video",
            "vision",
            "volume",
            "wifi",
        }
        if 2 <= len(terms) <= 5 and all(term in vocabulary for term in terms):
            if len(self.aliases) < 128:
                self.aliases.setdefault(key, key)
            return key
        if key not in self.aliases and len(self.aliases) >= 128:
            return "other_field"
        return self.aliases.setdefault(key, f"field_{len(self.aliases) + 1}")

    def project(self, record):
        rows = []

        def visit(value, path, depth):
            if depth > 5 or len(rows) >= 160:
                return
            row = {"path": path, "type": kind(value)}
            rows.append(row)
            name = path.rsplit(".", 1)[-1]
            if name in PRIVATE:
                row["redacted"] = True
            elif isinstance(value, dict):
                for k, v in islice(value.items(), 48):
                    visit(v, f"{path}.{self.key(k)}", depth + 1)
            elif isinstance(value, list):
                row["count"] = len(value)
                for item in value[:3]:
                    visit(item, f"{path}[]", depth + 1)
            elif name in {"endpoint", "url", "href"} and (hint := reference(value)):
                row["reference_template"] = hint

        visit(record, "device", 0)
        return rows

    def command_shape(self, body: str, command: str) -> dict:
        """Identify response grammar without exporting a vendor's free-form text."""
        if not body:
            return {"body_shape": "empty"}
        if body.startswith(("{", "[")):
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                return {"body_shape": "invalid_json"}
            return {"body_shape": kind(payload), "schema": self.project(payload)}
        if body.startswith("<"):
            return {"body_shape": "markup"}
        prefix, separator, value = body.partition(":")
        if separator:
            return {
                "body_shape": "prefixed_value",
                "prefix_matches": prefix.strip() == command,
                "value_shape": _text_shape(value.strip()),
            }
        return {"body_shape": _text_shape(body)}

    def inventory(self, record):
        status = record.get("device_status")
        status = status if isinstance(status, dict) else {}
        readings = []

        def add(field, section, path):
            value = section.get(field)
            safe = safe_value(field, value)
            state = "confirmed_readable" if safe is not None else "invalid_response"
            presence = "present"
            if field not in section or value is None or value == "":
                state = "no_data"
                presence = (
                    "absent"
                    if field not in section
                    else "null"
                    if value is None
                    else "empty"
                )
            readings.append(
                {
                    "capability": field,
                    "path": path + "." + field,
                    "status": state,
                    "presence": presence,
                    "type": kind(value) if field in section else None,
                    "value": safe,
                    "unit": {"temperature": "°C", "rssi": "dBm"}.get(field),
                    "confidence": "high" if safe is not None else "undetermined",
                }
            )

        required = {"device_model_id", "firmware_version", "status", "is_available"}
        for field in sorted(required | (record.keys() & FIELDS)):
            add(field, record, "device")
        telemetry = record.get("telemetry")
        if isinstance(telemetry, dict):
            for field in sorted(telemetry.keys() & FIELDS):
                add(field, telemetry, "device.telemetry")
        for field in sorted(status.keys() & FIELDS):
            add(field, status, "device.device_status")
        for key, required_field in (
            ("environment", "temperature"),
            ("device", "network_strength"),
            ("telemetry", None),
        ):
            section = status.get(key)
            section = section if isinstance(section, dict) else {}
            names = section.keys() & FIELDS
            if required_field:
                names.add(required_field)
            for field in sorted(names):
                add(field, section, "device.device_status." + key)

        advertised = []
        for container in (
            "device_settings",
            "settings",
            "device_capabilities",
            "capabilities",
        ):
            settings = record.get(container)
            if isinstance(settings, dict):
                items = [
                    {
                        **(value if isinstance(value, dict) else {"value": value}),
                        "key": key,
                    }
                    for key, value in islice(settings.items(), 64)
                ]
            elif isinstance(settings, list):
                items = [{"key": v} if isinstance(v, str) else v for v in settings[:64]]
            else:
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                    continue
                name = self.key(item["key"])
                entry = {
                    "capability": name,
                    "status": "advertised",
                    "path": "device." + container,
                    "value_type": kind(item.get("value")),
                    "presence": "absent"
                    if "value" not in item
                    else "null"
                    if item["value"] is None
                    else "empty"
                    if item["value"] == ""
                    else "present",
                    "confidence": "metadata_only",
                }
                if name in FIELDS:
                    raw = item.get("value")
                    entry["value"] = safe_value(name, raw)
                    if isinstance(raw, str) and raw.lower() in ENUMS:
                        entry["value"] = raw.lower()
                    elif name in {
                        "pan",
                        "tilt",
                        "zoom",
                        "saturation",
                        "motion_sensitivity",
                        "sound_sensitivity",
                        "lullabies",
                    }:
                        if type(raw) in {int, float} and -10000 <= raw <= 10000:
                            entry["value"] = raw
                        elif isinstance(raw, str) and re.fullmatch(
                            r"-?[0-9]{1,4}", raw
                        ):
                            entry["value"] = int(raw)
                    if type(raw) is bool:
                        entry["value"] = raw
                    for k in ("min", "max", "minimum", "maximum", "step"):
                        if (
                            type(item.get(k)) in {int, float}
                            and -100000 <= item[k] <= 100000
                        ):
                            entry[k] = item[k]
                    for k in ("modes", "options"):
                        if isinstance(item.get(k), list):
                            entry[k] = [
                                v
                                for v in item[k][:16]
                                if (isinstance(v, str) and v.lower() in ENUMS)
                                or (type(v) is int and -1000 <= v <= 1000)
                            ]
                advertised.append(entry)
        return {
            "schema": self.project(record),
            "readings": readings,
            "settings": advertised,
        }


def _text_shape(text: str) -> str:
    if re.fullmatch(r"-?[0-9]+(?:\\.[0-9]+)?", text):
        return "numeric_text"
    if not text:
        return "empty"
    return "other_text"

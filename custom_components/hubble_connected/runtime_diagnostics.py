"""Privacy-safe camera aliases, firmware labels and capability observations."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)


def new_camera_alias() -> str:
    """Make a runtime label independent of account, hardware, and network IDs."""
    return f"CAM-{uuid4().hex[:10]}"


def safe_firmware(value: str | None) -> str | None:
    """Accept a dotted numeric version with fewer components than an IPv4."""
    return (
        value
        if value and re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){1,2}", value)
        else None
    )


def safe_model(value: str | None) -> str | None:
    """Allow only the four-digit camera model code."""
    return value if value and re.fullmatch(r"[0-9]{4}", value) else None


class CapabilityObservations:
    """Track read-only getter evidence independently of transient availability."""

    def __init__(self) -> None:
        self.latest: dict[tuple[str, str], dict[str, str]] = {}
        self._observed: set[tuple[str, str, str]] = set()
        self.entity_reasons: dict[tuple[str, str, str, str], str] = {}

    def clear(self) -> None:
        """Discard observations made before identity resolution."""
        self.latest.clear()
        self._observed.clear()

    def update(
        self,
        alias: str,
        backend: str,
        values: Mapping[str, object],
        *,
        unavailable: Iterable[str] = (),
        unsupported: Iterable[str] = (),
    ) -> None:
        """Log changes in probe results without including the returned values."""
        unavailable = frozenset(unavailable)
        unsupported = frozenset(unsupported)
        states = {}
        for name, value in values.items():
            key = (alias, backend, name)
            if name in unsupported:
                states[name] = "unsupported"
            elif value is not None:
                self._observed.add(key)
                states[name] = "supported"
            elif name in unavailable or key in self._observed:
                states[name] = "temporarily_unavailable"
            else:
                states[name] = "unknown"
        if self.latest.get((alias, backend)) != states:
            self.latest[alias, backend] = states
            _LOGGER.debug(
                "Hubble camera=%s backend=%s capabilities=%s", alias, backend, states
            )

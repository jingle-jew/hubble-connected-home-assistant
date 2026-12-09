"""Manual, narrowly scoped validation for the 7101 test build."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall

BUILD = "7101-validation-01"
FIELDS = {
    "temperature": (-50, 100),
    "video_bitrate": (0, 100_000),
    "brightness": (0, 255),
    "night_vision_code": (0, 2),
    "image_flip_code": (0, 1),
}
# Existing 3667 command mappings, not yet verified on the 7101.
WRITE_RANGES = {
    "brightness": (1, 8),
    "night_vision_code": (0, 2),
    "image_flip_code": (0, 1),
}
COMMAND_TIMEOUT = 35
type Value = int | float


def valid_value(field: str, value: object) -> bool:
    """Accept only bounded numeric values; never include raw responses."""
    minimum, maximum = FIELDS[field]
    return (
        type(value) in (int, float) if field == "temperature" else type(value) is int
    ) and minimum <= value <= maximum


def reason(error: BaseException) -> str:
    """Return fixed categories, never exception text or transport details."""
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, TimeoutError):
        return "timeout"
    return {
        "OrbwebMediaBusy": "media_busy",
        "HubbleLocalProtocolError": "invalid_response",
        "HubbleOrbwebCommandProtocolError": "invalid_response",
        "HubbleCloudProtocolError": "invalid_response",
        "ValueError": "invalid_response",
    }.get(type(error).__name__, "request_failed")


async def async_validate_setting(
    field: str,
    read: Callable[[], Awaitable[Value]],
    write: Callable[[int], Awaitable[None]],
    *,
    cancel_requested: Callable[[], bool] | None = None,
) -> dict:
    """Try one bounded change, and verify the original even after setter errors."""
    report = {"result": "not_tested", "restoration": "not_required"}
    minimum, maximum = WRITE_RANGES[field]

    async def get() -> int:
        async with asyncio.timeout(COMMAND_TIMEOUT):
            value = await read()
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError
        return value

    async def set_value(value: int) -> None:
        async with asyncio.timeout(COMMAND_TIMEOUT):
            await write(value)

    try:
        initial = await get()
    except (Exception, asyncio.CancelledError) as error:
        report["reason"] = "initial_" + reason(error)
        return report
    if cancel_requested is not None and cancel_requested():
        report["reason"] = "validation_cancelled"
        return report

    alternative = initial + 1 if initial < maximum else initial - 1
    report.update(initial=initial, requested=alternative, result="failed")
    try:
        try:
            await set_value(alternative)
        except (Exception, asyncio.CancelledError) as error:
            report["setter_reason"] = reason(error)
        try:
            observed = await get()
            report["observed"] = observed
            if observed == alternative:
                report["result"] = "applied"
            else:
                report["reason"] = (
                    "value_unchanged" if observed == initial else "unexpected_value"
                )
        except (Exception, asyncio.CancelledError) as error:
            report["reason"] = reason(error)
    finally:
        # A timeout, rejection or cancellation does not prove a setter did not run.
        report["restoration"] = "unconfirmed"
        try:
            await set_value(initial)
        except (Exception, asyncio.CancelledError) as error:
            report["restore_setter_reason"] = reason(error)
        try:
            restored = await get()
            report["restored"] = restored
            if restored == initial:
                report["restoration"] = "confirmed"
            else:
                report["restore_reason"] = "value_mismatch"
        except (Exception, asyncio.CancelledError) as error:
            report["restore_reason"] = reason(error)
        if report["restoration"] != "confirmed":
            report["result"] = "failed"
            report["manual_check"] = field
    return report


def register_validation_action(hass: HomeAssistant) -> None:
    """Register one response-only action; nothing is executed during setup."""
    import voluptuous as vol
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.service import async_register_admin_service

    from .const import DOMAIN
    from .identity import device_identifier

    async def validate(call: ServiceCall) -> dict:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        matches = []
        if device is not None:
            for entry in hass.config_entries.async_entries(DOMAIN):
                if entry.state is not ConfigEntryState.LOADED:
                    continue
                runtime = entry.runtime_data
                coordinator = runtime.readings_7101
                if coordinator is None or entry.entry_id not in device.config_entries:
                    continue
                for registration_id in coordinator.cameras:
                    route = f"cloud:{registration_id}"
                    prefix = runtime.identity.prefix(route)
                    if (DOMAIN, device_identifier(prefix)) in device.identifiers:
                        matches.append((coordinator, registration_id))
        if len(matches) != 1:
            raise HomeAssistantError("Select exactly one supported 7101 (03.60.32).")
        coordinator, registration_id = matches[0]
        return await coordinator.async_validate(
            registration_id,
            allow_writes=call.data["allow_writes"],
            live_closed=call.data["live_closed"],
        )

    async_register_admin_service(
        hass,
        DOMAIN,
        "validate_camera",
        validate,
        schema=vol.Schema(
            {
                vol.Required("device_id"): vol.All(str, vol.Length(min=1)),
                vol.Optional("allow_writes", default=False): bool,
                vol.Optional("live_closed", default=False): bool,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )

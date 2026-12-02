"""On-demand, bounded capability discovery for one account-listed camera."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from .cloud import (
    CAMERAS_PATH,
    SUBSCRIPTIONS_PATH,
    HubbleCloudAuthError,
    HubbleCloudCamera,
    HubbleCloudCannotConnect,
    HubbleCloudClient,
    HubbleCloudJobTimeout,
    HubbleCloudProtocolError,
    HubbleCloudSession,
    _looks_like_auth_failure,
)
from .local import CommandReply, HubbleLocalProtocolError
from .orbweb import OrbwebAuthenticationError, OrbwebProtocolError
from .orbweb.pool import OrbwebMediaBusy
from .orbweb.rendezvous import (
    OrbwebRendezvousCannotConnect,
    OrbwebRendezvousProtocolError,
    OrbwebRendezvousRejected,
)
from .probe_registry import (
    BUILD,
    FIELDS,
    GETTERS,
    PROBE_VERSION,
    read_value,
    safe_value,
    safe_version,
)
from .probe_report import Schema, kind, new_camera_alias

_LOGGER = logging.getLogger(__name__)
MAX_REQUESTS = 32
MAX_SECONDS = 90
SPACING = 0.15
HTTP_COMMAND = "/?action=command&command={getter}"
DETAIL = "/v6/devices/{camera}.json"
PUBLISH = "/v1/devices/{camera}/publish_command.json"
JOB = "/v1/jobs/{job}"


class ProbeBusy(Exception):
    """One probe is already using this physical device."""


class BudgetExhausted(Exception):
    """The report contains all requests admitted before the limit."""


class RouteUnavailable(Exception):
    """The current LAN association could not be verified."""


CommandReader = Callable[[str, Callable[[], None]], Awaitable[CommandReply]]


@dataclass(slots=True, repr=False)
class Target:
    camera: HubbleCloudCamera
    profile: str
    video: str
    cloud: HubbleCloudClient | None
    session: HubbleCloudSession | None
    local_read: CommandReader | None = None
    orbweb_read: CommandReader | None = None


def classify(err, http=None):
    if (
        http == 401
        or isinstance(err, (HubbleCloudAuthError, OrbwebAuthenticationError))
        and http != 403
    ):
        return "authentication_error"
    if http == 403:
        return "permission_error"
    if isinstance(err, OrbwebMediaBusy):
        return "not_tested"
    if isinstance(err, RouteUnavailable):
        return "not_tested"
    if isinstance(err, (TimeoutError, HubbleCloudJobTimeout)) or isinstance(
        err.__cause__, TimeoutError
    ):
        return "timeout"
    if isinstance(
        err,
        (
            HubbleLocalProtocolError,
            OrbwebProtocolError,
            OrbwebRendezvousProtocolError,
            OrbwebRendezvousRejected,
        ),
    ):
        return "protocol_error"
    if isinstance(err, (HubbleCloudProtocolError, ValueError, TypeError)):
        return "invalid_response"
    if isinstance(
        err, (OSError, HubbleCloudCannotConnect, OrbwebRendezvousCannotConnect)
    ):
        return "transport_error"
    return "unverified"


def http_outcome(http):
    return {
        401: "authentication_error",
        403: "permission_error",
        204: "no_data",
        429: "rate_limited",
    }.get(http, "endpoint_responding")


class Discovery:
    def __init__(self, target, alias, version, transports):
        self.target = target
        self.selected = set(transports)
        self.schema = Schema()
        self.requests = 0
        self.current = None
        self.stopped = {}
        self.membership = {}
        self.started = monotonic()
        self.report = {
            "probe_version": PROBE_VERSION,
            "integration_version": version,
            "build": BUILD,
            "session": uuid4().hex[:12],
            "device_alias": alias,
            "started_at": datetime.now(UTC).isoformat(),
            "model": safe_value("model", target.camera.model_code),
            "device_model_id": safe_value(
                "device_model_id", target.camera.device_model_id
            ),
            "firmware": safe_version(target.camera.firmware_version),
            "cloud_profile": target.profile,
            "video_backend": target.video,
            "selected_transports": sorted(self.selected),
            "available_transports": [
                t
                for t, available in (
                    ("cloud_inventory", target.session),
                    ("cloud_jobs", target.session),
                    ("lan_http", target.local_read),
                    ("orbweb_lan_http", target.orbweb_read),
                )
                if available
            ],
            "observations": [],
            "capabilities": [],
            "transport_notes": {
                "orbweb_relay": "not_tested_runtime_disabled",
                "rtsp": "cached_route_only",
            },
        }

    def reserve(self):
        if self.requests >= MAX_REQUESTS:
            raise BudgetExhausted
        self.requests += 1

    def operation(self, transport, method, endpoint, command=None):
        rows = self.report["observations"]
        row = {
            "id": f"obs-{len(rows) + 1}",
            "transport": transport,
            "method": method,
            "endpoint": endpoint,
            "status": "not_tested",
            "requests": [],
        }
        if command:
            row["command"] = command
        rows.append(row)
        return row

    def capability(self, name, row, status, value=None, unit=None, **extra):
        evidence = {
            "capability": name,
            "evidence": row["id"],
            "transport": row["transport"],
            "status": status,
            "value": value,
            "unit": unit,
            "type": kind(value),
            "confidence": "high" if status == "confirmed_readable" else "undetermined",
        }
        evidence.update(extra)
        self.report["capabilities"].append(evidence)

    @contextmanager
    def exchange(self, method, path):
        self.reserve()
        if path in {CAMERAS_PATH, SUBSCRIPTIONS_PATH}:
            endpoint = path
        elif path.startswith("/v1/jobs/"):
            endpoint = JOB
        elif path.endswith("/publish_command.json"):
            endpoint = PUBLISH
        else:
            endpoint = DETAIL
        request = {"method": method.upper(), "endpoint": endpoint}
        self.current["requests"].append(request)
        started = monotonic()

        class Exchange:
            def response(_, status, mime):
                request.update(
                    http_status=status,
                    response_type=mime
                    if mime in {"application/json", "text/plain", "text/html"}
                    else "other",
                )

            def decoded(_, payload):
                request["body_type"] = kind(payload)
                if not isinstance(payload, dict):
                    return
                data = payload.get("data")
                status = payload.get("status")
                if str(status) in {
                    "200",
                    "202",
                    "400",
                    "401",
                    "403",
                    "404",
                    "429",
                    "500",
                    "503",
                }:
                    request["application_status"] = int(status)
                if request.get("http_status", 500) >= 300 or (
                    status is not None and str(status) not in {"200", "202"}
                ):
                    return
                if _looks_like_auth_failure(payload):
                    return
                selected = self.target.camera.registration_id
                records = []
                if endpoint == CAMERAS_PATH and isinstance(data, list):
                    records = data
                elif endpoint == DETAIL and isinstance(data, dict):
                    records = [data]
                elif (
                    endpoint == SUBSCRIPTIONS_PATH
                    and isinstance(data, dict)
                    and isinstance(data.get("devices"), list)
                ):
                    records = data["devices"]
                elif endpoint in {PUBLISH, JOB}:
                    obj = payload.get("responsePojo") if endpoint == PUBLISH else data
                    if isinstance(obj, dict) and str(obj.get("status")) in {
                        "200",
                        "202",
                        "400",
                        "401",
                        "403",
                        "404",
                        "500",
                    }:
                        request["job_status"] = int(obj["status"])
                    if endpoint == JOB and isinstance(obj, dict):
                        out = obj.get("output")
                        if isinstance(out, dict):
                            message = out.get("DeviceResponseMessage")
                            request["result_type"] = kind(message)
                            if "DeviceResponseMessage" in out and (
                                message is None or message == ""
                            ):
                                request["device_result"] = "no_data"
                            if isinstance(message, str) and message.strip().lower() in {
                                "unsupported command",
                                "unknown command",
                                "command not supported",
                            }:
                                request["device_result"] = "unsupported"
                    return
                record = next(
                    (
                        r
                        for r in records
                        if isinstance(r, dict) and r.get("registration_id") == selected
                    ),
                    None,
                )
                request["selected_device_present"] = record is not None
                if record is not None:
                    request.update(self.schema.inventory(record))

        try:
            yield Exchange()
        finally:
            request["duration_ms"] = round((monotonic() - started) * 1000)

    async def run(self):
        r = self.report
        alias = r["device_alias"]
        _LOGGER.debug(
            "Capability probe %s start build=%s version=%s camera=%s "
            "model=%s firmware=%s transports=%s",
            r["session"],
            BUILD,
            PROBE_VERSION,
            alias,
            r["model"],
            r["firmware"],
            r["selected_transports"],
        )
        self.client = (
            self.target.cloud.observed(self.exchange) if self.target.cloud else None
        )
        plans = self.plan()
        if "cloud_inventory" in self.selected:
            self.record_cached_inventory()
        outcome = "complete"
        try:
            async with asyncio.timeout(MAX_SECONDS):
                for row, g, method in plans:
                    t = row["transport"]
                    reason = None
                    if t not in self.selected:
                        reason = "not_selected"
                    elif t not in r["available_transports"]:
                        reason = "route_unavailable"
                    elif t in self.stopped:
                        reason = self.stopped[t]
                    elif self.requests >= MAX_REQUESTS:
                        reason = "request_budget"
                        outcome = "partial"
                    if reason:
                        row["reason"] = reason
                        continue
                    self.current = row
                    row["attempted"] = True
                    before = monotonic()
                    try:
                        await asyncio.sleep(SPACING)
                        async with asyncio.timeout(35 if t == "orbweb_lan_http" else 8):
                            await self.execute(row, g, method)
                    except BudgetExhausted:
                        row.update(status="not_tested", reason="request_budget")
                        outcome = "partial"
                    except asyncio.CancelledError:
                        row.update(status="not_tested", reason="interrupted")
                        raise
                    except Exception as err:
                        req = row["requests"][-1] if row["requests"] else {}
                        code = next(
                            (
                                code
                                for code in (
                                    req.get("http_status"),
                                    req.get("application_status"),
                                    req.get("job_status"),
                                )
                                if code is not None and code >= 300
                            ),
                            None,
                        )
                        row["status"] = classify(err, code)
                        if code is not None and code >= 300:
                            row["status"] = http_outcome(code)
                        if (
                            t == "cloud_inventory"
                            and row["status"] == "authentication_error"
                        ):
                            self.stopped.update(
                                dict.fromkeys(
                                    self.selected, "account_authentication_rejected"
                                )
                            )
                        if req.get("job_status") == 200 and req.get(
                            "device_result"
                        ) in {"unsupported", "no_data"}:
                            row["status"] = req["device_result"]
                        if isinstance(err, OrbwebMediaBusy):
                            row["reason"] = "media_in_use"
                        elif isinstance(err, RouteUnavailable):
                            row["reason"] = "identity_unverified"
                        else:
                            row["reason"] = (
                                "getter_value_rejected"
                                if row["status"] == "invalid_response"
                                else "request_failed"
                            )
                        if req:
                            req.setdefault("result", row["status"])
                    finally:
                        row["duration_ms"] = round((monotonic() - before) * 1000)
                    if (
                        row["status"]
                        in {
                            "authentication_error",
                            "permission_error",
                            "transport_error",
                            "rate_limited",
                        }
                        or row.get("reason") in {"media_in_use", "identity_unverified"}
                        or (
                            row["status"] == "timeout"
                            and t in {"lan_http", "orbweb_lan_http"}
                        )
                    ):
                        self.stopped[t] = row.get("reason", row["status"])
                    _LOGGER.debug(
                        "Capability probe %s camera=%s observation=%s",
                        r["session"],
                        alias,
                        {
                            **row,
                            "requests": [
                                {k: v for k, v in req.items() if k != "schema"}
                                | {
                                    "schema_fields": [
                                        x["path"] for x in req.get("schema", [])
                                    ][:32]
                                }
                                for req in row["requests"]
                            ],
                        },
                    )
        except TimeoutError:
            outcome = "timeout"
            if self.current and self.current.get("reason") == "interrupted":
                self.current.update(status="timeout", reason="session_deadline")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self.finish(plans, outcome)
        return r

    def record_cached_inventory(self):
        """Keep setup evidence even if a fresh query now fails or returns less."""
        camera = self.target.camera
        row = self.operation("cloud_inventory", "CACHE", "account_inventory_at_setup")
        row["status"] = "unverified"
        row["reason"] = "normalized_at_setup"
        for name, raw in (
            ("temperature", camera.cloud_temperature),
            ("network_strength", camera.network_strength),
            ("status", camera.status),
            ("is_available", camera.is_available),
        ):
            value = safe_value(name, raw)
            if value is not None:
                self.capability(name, row, "unverified", value, source="setup_cache")
        for key in list(camera.settings)[:64]:
            self.capability(
                self.schema.key(key),
                row,
                "advertised",
                source="setup_cache",
                confidence="metadata_only",
            )

    def plan(self):
        plans = []
        for path, method in (
            (CAMERAS_PATH, "async_get_cameras"),
            (SUBSCRIPTIONS_PATH, "async_get_subscription_camera_ids"),
            (DETAIL, "async_get_camera"),
        ):
            plans.append((self.operation("cloud_inventory", "GET", path), None, method))
        for g in GETTERS:
            for transport, enabled in (
                ("orbweb_lan_http", g.orbweb),
                ("lan_http", True),
                ("cloud_jobs", bool(g.cloud_method)),
            ):
                if enabled:
                    job = transport == "cloud_jobs"
                    row = self.operation(
                        transport,
                        "POST" if job else "GET",
                        PUBLISH if job else HTTP_COMMAND,
                        g.command.upper() if job else g.command,
                    )
                    plans.append((row, g, g.cloud_method if job else None))
        return plans

    def finish(self, plans, outcome):
        r = self.report
        alias = r["device_alias"]
        for row, g, _ in plans:
            status = row["status"]
            if status == "not_tested":
                row.setdefault("reason", outcome)
            if g:
                self.capability(g.capability, row, status, row.get("value"), g.unit)
            for req in row["requests"]:
                for x in req.get("readings", []) + req.get("settings", []):
                    self.capability(
                        x["capability"],
                        row,
                        **{k: v for k, v in x.items() if k != "capability"},
                    )
        for name in sorted(FIELDS - {item["capability"] for item in r["capabilities"]}):
            self.report["capabilities"].append(
                {
                    "capability": name,
                    "evidence": None,
                    "transport": None,
                    "status": "unverified",
                    "reason": "no_observation",
                    "confidence": "undetermined",
                }
            )
        r["tested_transports"] = sorted(
            {
                row["transport"]
                for row, _, _ in plans
                if row["requests"]
                or (row.get("attempted") and row["status"] != "not_tested")
            }
        )
        r["attempted_transports"] = sorted(
            {row["transport"] for row, _, _ in plans if row.get("attempted")}
        )
        r["unverified_capabilities"] = sorted(
            {
                x["capability"]
                for x in r["capabilities"]
                if x.get("reason") == "no_observation"
            }
        )
        r["unknown_fields"] = sorted(set(self.schema.aliases.values()))
        r["duration_ms"] = round((monotonic() - self.started) * 1000)
        r["request_count"] = self.requests
        r["errors"] = [
            row["id"]
            for row, _, _ in plans
            if row["status"]
            in {
                "transport_error",
                "authentication_error",
                "permission_error",
                "invalid_response",
                "protocol_error",
                "timeout",
                "rate_limited",
            }
        ]
        r["timeouts"] = [row["id"] for row, _, _ in plans if row["status"] == "timeout"]
        r["outcome"] = outcome
        readable = {}
        for item in r["capabilities"]:
            if item["status"] == "confirmed_readable":
                readable.setdefault(item["capability"], []).append(item)
        r["comparisons"] = [
            {
                "capability": name,
                "observations": [v["evidence"] for v in items],
                "agreement": "same_value"
                if len({(v["unit"], v["value"]) for v in items}) == 1
                else "different_values",
            }
            for name, items in readable.items()
            if len(items) > 1
        ]
        r["conclusions"] = {
            s: sorted({x["capability"] for x in r["capabilities"] if x["status"] == s})
            for s in (
                "advertised",
                "confirmed_readable",
                "confirmed_writable",
                "unsupported",
            )
        }
        _LOGGER.debug(
            "Capability probe %s finish camera=%s outcome=%s requests=%d "
            "duration_ms=%d conclusions=%s",
            r["session"],
            alias,
            outcome,
            self.requests,
            r["duration_ms"],
            r["conclusions"],
        )

    async def execute(self, row, g, method):
        t = row["transport"]
        if t in {"cloud_jobs", "cloud_inventory"}:
            args = [self.target.session]
            if t == "cloud_jobs" or row["endpoint"] == DETAIL:
                args.append(self.target.camera.registration_id)
            value = await getattr(self.client, method)(*args)
            req = row["requests"][-1]
            for code in (req.get("application_status"), req.get("job_status")):
                if code is not None and code >= 300:
                    row["status"] = http_outcome(code)
                    return
            if t == "cloud_jobs":
                row.update(status="confirmed_readable", value=value)
            else:
                if row["endpoint"] in {CAMERAS_PATH, SUBSCRIPTIONS_PATH}:
                    self.membership[row["endpoint"]] = req.get(
                        "selected_device_present"
                    )
                    if len(self.membership) == 2 and all(
                        found is False for found in self.membership.values()
                    ):
                        self.stopped.update(
                            dict.fromkeys(self.selected, "account_membership_changed")
                        )
                row["status"] = (
                    "endpoint_responding"
                    if req.get("selected_device_present")
                    else "no_data"
                )
            return
        read = self.target.local_read if t == "lan_http" else self.target.orbweb_read
        req = {
            "method": "GET",
            "endpoint": HTTP_COMMAND,
        }

        def admit():
            self.reserve()
            row["requests"].append(req)

        before = monotonic()
        try:
            reply = await read(g.command, admit)
        finally:
            req["duration_ms"] = round((monotonic() - before) * 1000)
        req.update(http_status=reply.status, response_type=reply.media_type)
        row["status"] = http_outcome(reply.status)
        if reply.status != 200:
            return
        req.update(self.schema.command_shape(reply.body, g.command))
        if not reply.body:
            row["status"] = "no_data"
        elif reply.body.lower() in {
            "unknown command",
            "unsupported command",
            "command not supported",
        }:
            row["status"] = "unsupported"
        elif reply.media_type in {"unspecified", "text/plain"}:
            try:
                value = read_value(g, reply.body)
            except (HubbleLocalProtocolError, ValueError):
                value = None
            row["status"] = (
                "confirmed_readable" if value is not None else "invalid_response"
            )
            if value is not None:
                row["value"] = value
        else:
            row["status"] = "invalid_response"


@dataclass
class ProbeStore:
    """Only sanitized reports survive the action, until this entry unloads."""

    aliases: dict = field(default_factory=dict, repr=False)
    reports: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict, repr=False)

    async def discover(self, target, version, transports, locks):
        key = target.camera.registration_id
        if key in locks:
            raise ProbeBusy
        locks.add(key)
        try:
            if key not in self.aliases:
                self.aliases[key] = new_camera_alias()
            alias = self.aliases[key]
            probe = Discovery(target, alias, version, transports)
            self.active[key] = asyncio.current_task()
            try:
                return await probe.run()
            finally:
                self.reports[alias] = probe.report
                self.active.pop(key, None)
        finally:
            locks.discard(key)

    async def cancel(self):
        tasks = tuple(self.active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

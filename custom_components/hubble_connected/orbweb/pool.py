"""Lazy, reusable direct-LAN mappings for multiple owned cameras."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any
from uuid import uuid4

from .authentication import OrbwebAuthenticationError
from .framing import OrbwebProtocolError
from .identity import OrbwebClientIdentity
from .lan_client import async_open_lan_rtsp_mapping
from .playback_diagnostic import PlaybackAttempt, PlaybackCapture
from .port_mapping import (
    DEFAULT_REMOTE_RTSP_PORT,
    LOCAL_CLOSE_TIMEOUT,
    OrbwebPortMapping,
    _async_close_writer,
)
from .rendezvous import OrbwebRendezvousClient, OrbwebRendezvousError

SourceAddressResolver = Callable[[str], Awaitable[str]]
MappingOpener = Callable[..., Awaitable[OrbwebPortMapping]]
UpstreamConnector = Callable[
    [], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]

_LOGGER = logging.getLogger(__name__)
ORBWEB_CONNECTION_ERRORS = (
    EOFError,
    OSError,
    OrbwebProtocolError,
    OrbwebRendezvousError,
)
RTSP_RECONNECT_DELAYS = (0, 1, 3)


def orbweb_error_scope(error: BaseException) -> str:
    """Classify a setup failure without formatting the exception message."""
    if isinstance(error, OrbwebAuthenticationError):
        return "authentication"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, OrbwebProtocolError):
        return "protocol"
    if isinstance(error, OrbwebRendezvousError):
        return "rendezvous"
    return "transport"


class OrbwebStablePort:
    """Keep one loopback port stable while Orbweb transports are replaced."""

    host = "127.0.0.1"

    def __init__(
        self,
        upstream_connector: UpstreamConnector,
        *,
        camera_alias: str = "unknown",
        observer_factory: Callable[[], PlaybackAttempt | None] | None = None,
        observed_connector: Callable[
            [PlaybackAttempt],
            Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]],
        ]
        | None = None,
    ) -> None:
        self._upstream_connector = upstream_connector
        self._camera_alias = camera_alias
        self._observer_factory = observer_factory
        self._observed_connector = observed_connector
        self._server: asyncio.AbstractServer | None = None
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self.port = 0
        self._close_task: asyncio.Task[None] | None = None

    @property
    def is_closed(self) -> bool:
        """Return whether this listener has stopped accepting connections."""
        return self._close_task is not None or (
            self._server is not None and not self._server.is_serving()
        )

    async def async_start(self) -> None:
        """Bind the stable listener before returning its endpoint."""
        if self._server is not None or self.is_closed:
            raise RuntimeError("Orbweb stable port cannot be started")
        self._server = await asyncio.start_server(
            self._async_handle_client,
            host=self.host,
            port=0,
        )
        sockets = self._server.sockets
        if not sockets:
            await self.async_close()
            raise RuntimeError("Orbweb stable port has no listening socket")
        self.port = int(sockets[0].getsockname()[1])

    async def _async_handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Bridge one client to the currently healthy Orbweb mapping."""
        if self.is_closed:
            await _async_close_writer(writer, timeout=LOCAL_CLOSE_TIMEOUT)
            return

        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        self._writers.add(writer)
        _LOGGER.debug(
            "Orbweb camera=%s stable_client=open active=%d",
            self._camera_alias,
            len(self._client_tasks),
        )
        observation = self._observer_factory() if self._observer_factory else None
        stop_reason = "connection_failed"
        upstream_writer: asyncio.StreamWriter | None = None
        relays: tuple[asyncio.Task[None], ...] = ()
        try:
            if observation is not None and self._observed_connector is not None:
                upstream_reader, upstream_writer = await self._observed_connector(
                    observation
                )
            else:
                upstream_reader, upstream_writer = await self._upstream_connector()
            stop_reason = "relay_error"
            self._writers.add(upstream_writer)
            relays = (
                asyncio.create_task(
                    _async_relay(reader, upstream_writer, observation, False)
                ),
                asyncio.create_task(
                    _async_relay(upstream_reader, writer, observation, True)
                ),
            )
            done, _ = await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
            for relay in done:
                relay.result()
            stop_reason = (
                "both_closed"
                if len(done) == 2
                else "client_closed"
                if relays[0] in done
                else "upstream_closed"
            )
        except asyncio.CancelledError:
            stop_reason = "cancelled"
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Orbweb camera=%s stable_client=failed error=%s",
                self._camera_alias,
                type(err).__name__,
            )
        finally:
            if observation is not None:
                observation.stop(stop_reason)
            for relay in relays:
                if not relay.done():
                    relay.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
            for owned_writer in (writer, upstream_writer):
                if owned_writer is not None:
                    await _async_close_writer(owned_writer, timeout=LOCAL_CLOSE_TIMEOUT)
                    self._writers.discard(owned_writer)
            if task is not None:
                self._client_tasks.discard(task)
            _LOGGER.debug(
                "Orbweb camera=%s stable_client=closed active=%d",
                self._camera_alias,
                len(self._client_tasks),
            )

    async def async_close(self) -> None:
        """Close the stable listener and every active relay."""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._async_close())
        await asyncio.shield(self._close_task)

    async def _async_close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
        writers = tuple(self._writers)
        tasks = tuple(self._client_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(
                _async_close_writer(writer, timeout=LOCAL_CLOSE_TIMEOUT)
                for writer in writers
            ),
            return_exceptions=True,
        )
        if server is not None:
            await server.wait_closed()


async def _async_relay(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    observation: PlaybackAttempt | None = None,
    from_camera: bool = False,
) -> None:
    """Copy bytes unchanged; optionally inspect the existing TCP stream."""
    while data := await reader.read(64 * 1024):
        if observation is not None:
            observation.feed(from_camera, data)
        writer.write(data)
        await writer.drain()


class OrbwebLanMappingPool:
    """Open one multi-port Orbweb mapping per camera, only when requested."""

    def __init__(
        self,
        session: Any,
        target_ids: Mapping[str, str],
        *,
        auth_accounts: Mapping[str, str] | None = None,
        auth_passwords: Mapping[str, str] | None = None,
        source_route_hosts: Mapping[str, str | None] | None = None,
        rendezvous_client: OrbwebRendezvousClient | None = None,
        source_address_resolver: SourceAddressResolver | None = None,
        mapping_opener: MappingOpener = async_open_lan_rtsp_mapping,
        identity: OrbwebClientIdentity | None = None,
        camera_aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._target_ids = dict(target_ids)
        self._camera_aliases = {
            host: (camera_aliases or {}).get(host, f"CAM-{index:02d}")
            for index, host in enumerate(self._target_ids, start=1)
        }
        self._auth_accounts = dict(auth_accounts or {})
        self._auth_passwords = dict(auth_passwords or {})
        self._source_route_hosts = dict(source_route_hosts or {})
        if not self._auth_accounts.keys() <= self._target_ids.keys():
            raise ValueError("Orbweb account has no matching camera target")
        if not self._auth_passwords.keys() <= self._target_ids.keys():
            raise ValueError("Orbweb password has no matching camera target")
        if not self._source_route_hosts.keys() <= self._target_ids.keys():
            raise ValueError("Orbweb route host has no matching camera target")
        self._rendezvous = rendezvous_client or OrbwebRendezvousClient(session)
        self._source_address_resolver = (
            source_address_resolver or async_source_ipv4_address
        )
        self._mapping_opener = mapping_opener
        self._identity = identity or OrbwebClientIdentity()
        self._mappings: dict[str, OrbwebPortMapping] = {}
        self._mapping_contexts: dict[str, str] = {}
        self._opening: set[asyncio.Task[OrbwebPortMapping]] = set()
        self._failures: dict[str, tuple[int, float]] = {}
        self._close_task: asyncio.Task[None] | None = None
        self._stable_ports: dict[tuple[str, int], OrbwebStablePort] = {}
        self._locks = {host: asyncio.Lock() for host in self._target_ids}
        self._stable_locks = {host: asyncio.Lock() for host in self._target_ids}
        self._closed = False
        self.playback_capture = PlaybackCapture()

    def __repr__(self) -> str:
        """Report only a count; camera identifiers are sensitive metadata."""
        return f"{type(self).__name__}(camera_count={len(self._target_ids)})"

    @property
    def hosts(self) -> frozenset[str]:
        """Return camera keys with an Orbweb stream identity."""
        return frozenset(self._target_ids)

    async def async_get_mapping(self, host: str) -> OrbwebPortMapping:
        """Return a healthy mapping, establishing or replacing it as needed."""
        if self._closed:
            raise RuntimeError("Orbweb mapping pool is closed")
        try:
            lock = self._locks[host]
        except KeyError as err:
            raise KeyError("Camera has no Orbweb stream identity") from err

        async with lock:
            if self._closed:
                raise RuntimeError("Orbweb mapping pool is closed")
            mapping = self._mappings.get(host)
            if (
                mapping is not None
                and not mapping.is_closed
                and mapping.terminal_error is None
            ):
                _LOGGER.debug("Orbweb %s state=reused", self._mapping_contexts[host])
                return mapping
            if mapping is not None:
                await mapping.async_close()
            if self._closed:
                raise RuntimeError("Orbweb mapping pool is closed")
            attempt = asyncio.create_task(self._async_open_mapping(host))
            self._opening.add(attempt)
            try:
                return await attempt
            finally:
                self._opening.discard(attempt)

    async def _async_open_mapping(self, host: str) -> OrbwebPortMapping:
        failures, retry_at = self._failures.get(host, (0, 0.0))
        loop = asyncio.get_running_loop()
        if loop.time() < retry_at:
            raise ConnectionError("Orbweb connection is cooling down")

        target_id = self._target_ids[host]
        alias = self._camera_aliases[host]
        log_context = f"camera={alias} tunnel={uuid4().hex[:12]}"
        stage = "rendezvous"
        _LOGGER.debug("Orbweb %s state=opening", log_context)
        try:
            servers = await self._rendezvous.async_get_servers(target_id)
            stage = "source_route"
            route_host = self._source_route_hosts.get(host, host)
            source_address = await self._source_address_resolver(
                route_host if route_host is not None else servers.tat_server
            )
            mapping_kwargs: dict[str, Any] = {
                "target_id": target_id,
                "identity": self._identity,
                "local_addresses": (source_address,),
                "log_context": log_context,
            }
            if auth_password := self._auth_passwords.get(host):
                mapping_kwargs["auth_password"] = auth_password
                if auth_account := self._auth_accounts.get(host):
                    mapping_kwargs["auth_account"] = auth_account

            stage = "tunnel_setup"
            mapping = await self._mapping_opener(servers, **mapping_kwargs)
            if self._closed or mapping.is_closed or mapping.terminal_error is not None:
                await mapping.async_close()
                raise ConnectionAbortedError("Orbweb mapping closed during setup")
            self._mappings[host] = mapping
            self._mapping_contexts[host] = log_context
        except ORBWEB_CONNECTION_ERRORS as err:
            delay = 2 ** min(failures, 4)
            self._failures[host] = (min(failures + 1, 4), loop.time() + delay)
            _LOGGER.debug(
                "Orbweb %s state=open_failed stage=%s error_scope=%s error=%s "
                "retry_in=%ds",
                log_context,
                stage,
                orbweb_error_scope(err),
                type(err).__name__,
                delay,
            )
            raise
        self._failures.pop(host, None)
        _LOGGER.debug("Orbweb %s state=ready", log_context)
        return mapping

    async def async_get_stable_mapping(
        self,
        host: str,
        remote_port: int = DEFAULT_REMOTE_RTSP_PORT,
    ) -> OrbwebStablePort:
        """Return a persistent endpoint for one renewable camera-side port."""
        if self._closed:
            raise RuntimeError("Orbweb mapping pool is closed")
        try:
            lock = self._stable_locks[host]
        except KeyError as err:
            raise KeyError("Camera has no Orbweb stream identity") from err

        async with lock:
            if self._closed:
                raise RuntimeError("Orbweb mapping pool is closed")
            stable_key = (host, remote_port)
            stable_port = self._stable_ports.get(stable_key)
            if stable_port is not None:
                if not stable_port.is_closed:
                    return stable_port
                await stable_port.async_close()
            stable_port = OrbwebStablePort(
                partial(self._async_connect_upstream, host, remote_port),
                camera_alias=self._camera_aliases[host],
                observer_factory=partial(
                    self.playback_capture.begin, host, remote_port
                ),
                observed_connector=partial(
                    self._async_connect_upstream, host, remote_port
                ),
            )
            await stable_port.async_start()
            if self._closed:
                await stable_port.async_close()
                raise ConnectionAbortedError("Orbweb mapping pool is closed")
            self._stable_ports[stable_key] = stable_port
            return stable_port

    async def _async_connect_upstream(
        self,
        host: str,
        remote_port: int,
        observation: PlaybackAttempt | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect a stable client on demand, sharing the pool's camera backoff."""
        alias = self._camera_aliases[host]
        for attempt, delay in enumerate(RTSP_RECONNECT_DELAYS, start=1):
            if delay:
                await asyncio.sleep(delay)
            if self._closed:
                raise ConnectionAbortedError("Orbweb mapping pool is closed")
            try:
                mapping = await self.async_get_mapping(host)
                if observation is not None:
                    observation.tunnel_ready()
                try:
                    connection = await asyncio.open_connection(
                        mapping.host, mapping.local_port(remote_port)
                    )
                except ConnectionRefusedError:
                    # A stale listener may have closed after the cache lookup.
                    await mapping.async_close()
                    raise
            except ORBWEB_CONNECTION_ERRORS as err:
                if observation is not None:
                    observation.tunnel_failed(orbweb_error_scope(err))
                _LOGGER.debug(
                    "Orbweb camera=%s rtsp_connect=failed attempt=%d remote_port=%d "
                    "error_scope=%s error=%s",
                    alias,
                    attempt,
                    remote_port,
                    orbweb_error_scope(err),
                    type(err).__name__,
                )
                if attempt == len(RTSP_RECONNECT_DELAYS):
                    raise
            else:
                if attempt > 1:
                    _LOGGER.debug(
                        "Orbweb camera=%s rtsp_connect=recovered attempt=%d",
                        alias,
                        attempt,
                    )
                if observation is not None:
                    observation.proxy_connected()
                return connection
        raise AssertionError("Orbweb reconnect delays must contain an initial attempt")

    def arm_playback_capture(self, key: str, port: int, alias: str):
        """Observe only new connections to the selected existing route."""
        if self._closed or key not in self.hosts:
            raise RuntimeError("Playback route unavailable")
        stable = self._stable_ports.get((key, port))
        if stable is not None and stable._client_tasks:
            raise RuntimeError("Close active camera views before arming")
        return self.playback_capture.arm(key, port, alias)

    async def async_close(self) -> None:
        """Close every owned mapping and reject later stream requests."""
        self.playback_capture.finish()
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._async_close())
        await asyncio.shield(self._close_task)

    async def _async_close(self) -> None:
        stable_ports = tuple(self._stable_ports.values())
        mappings = tuple(self._mappings.values())
        opening = tuple(self._opening)
        self._stable_ports.clear()
        self._mappings.clear()
        self._mapping_contexts.clear()
        # Stable clients may be awaiting the same tasks. Cancel each opener
        # once and let its owner finish before cancelling associated clients.
        for attempt in opening:
            attempt.cancel()
        await asyncio.gather(*opening, return_exceptions=True)
        for lock in self._stable_locks.values():
            async with lock:
                pass
        await asyncio.gather(
            *(stable_port.async_close() for stable_port in stable_ports),
            *(mapping.async_close() for mapping in mappings),
            return_exceptions=True,
        )


async def async_source_ipv4_address(remote_host: str) -> str:
    """Resolve the local IPv4 selected by the kernel route to a peer."""
    return await asyncio.to_thread(_source_ipv4_address, remote_host)


def _source_ipv4_address(remote_host: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect selects a route without transmitting an application packet.
        sock.connect((remote_host, 9))
        return str(sock.getsockname()[0])
    finally:
        sock.close()

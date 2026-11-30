"""Loopback TCP mapping carried by an established Orbweb tunnel."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from ipaddress import IPv4Address
from typing import Any
from uuid import uuid4

from .framing import (
    MAX_PAYLOAD_LENGTH,
    BasePacket,
    OrbwebCommand,
    OrbwebProtocolError,
    async_read_packet,
    async_write_packet,
)
from .tunnel import (
    MappingAnnouncement,
    TunnelCipher,
    TunnelFrame,
    TunnelHeader,
    TunnelOperation,
    TunnelStreamRole,
    decode_tunnel_packet,
    encode_tunnel_packet,
)

DEFAULT_REMOTE_RTSP_PORT = 6667
DEFAULT_KEEPALIVE_INITIAL_DELAY = 2.0
DEFAULT_KEEPALIVE_INTERVAL = 8.0
DEFAULT_STREAM_CHUNK_SIZE = 16 * 1024
MAX_MISSED_KEEPALIVES = 5
MAX_RETIRED_STREAMS = 256
MAX_PENDING_BYTES = MAX_PAYLOAD_LENGTH
MAX_PENDING_FRAMES = 256
LOCAL_CLOSE_TIMEOUT = 2.0
LOCAL_DRAIN_TIMEOUT = 5.0
TUNNEL_WRITE_TIMEOUT = 15.0

ServerFactory = Callable[..., Awaitable[Any]]

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _StreamRoute:
    request_id: int
    local_port: int
    remote_port: int
    receive_sequence: int = 0
    remote_disconnect: bool = False
    local_disconnect_pending: bool = False


@dataclass(slots=True, repr=False)
class _MappedStream:
    route: _StreamRoute
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    started_at: float
    pending: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue)
    pending_bytes: int = 0
    delivery: asyncio.Task[str] | None = None
    reason: str | None = None
    bytes_sent: int = 0
    bytes_received: int = 0
    first_data_ms: float | None = None


class OrbwebPortMapping:
    """Expose camera TCP ports through one established Orbweb tunnel."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        cipher: TunnelCipher,
        *,
        remote_port: int,
        keepalive_initial_delay: float,
        keepalive_interval: float,
        log_context: str | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._cipher = cipher
        self._remote_port = _validate_port(remote_port, "remote")
        self._keepalive_initial_delay = _validate_delay(
            keepalive_initial_delay, "initial keepalive"
        )
        self._keepalive_interval = _validate_delay(
            keepalive_interval, "keepalive interval"
        )
        self._servers: dict[int, Any] = {}
        self._local_host = ""
        self._local_ports: dict[int, int] = {}
        self._streams: dict[int, _MappedStream] = {}
        self._retired_streams: dict[int, _StreamRoute] = {}
        self._local_tasks: set[asyncio.Task[None]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._log_context = log_context or f"tunnel={uuid4().hex[:12]}"
        self._next_request_id = 0
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._missed_keepalives = 0
        self._started_at: float | None = None
        self._sent_keepalives = 0
        self._received_keepalives = 0
        self._sent_tunnel_frames = 0
        self._received_tunnel_frames = 0
        self._last_received_frame: tuple[int, int, int] | None = None
        self._closed = False
        self._terminal_error: BaseException | None = None

    def __repr__(self) -> str:
        """Avoid exposing proxied application data in diagnostics."""
        return f"{type(self).__name__}()"

    @property
    def host(self) -> str:
        """Return the loopback address of the local TCP endpoint."""
        return self._local_host

    @property
    def port(self) -> int:
        """Return the selected local TCP port."""
        return self.local_port(self._remote_port)

    @property
    def remote_port(self) -> int:
        """Return the camera-side loopback port represented by this mapping."""
        return self._remote_port

    def local_port(self, remote_port: int) -> int:
        """Return the loopback port representing one camera-side port."""
        try:
            return self._local_ports[_validate_port(remote_port, "remote")]
        except KeyError as err:
            raise KeyError("Remote port is not mapped on this tunnel") from err

    @property
    def is_closed(self) -> bool:
        """Return whether listener and tunnel ownership have ended."""
        return self._closed

    @property
    def terminal_error(self) -> BaseException | None:
        """Return the protocol or transport error that stopped the mapping."""
        return self._terminal_error

    def _start(
        self,
        servers: dict[int, Any],
        host: str,
        local_ports: dict[int, int],
    ) -> None:
        self._servers = servers
        self._local_host = host
        self._local_ports = local_ports
        self._started_at = asyncio.get_running_loop().time()
        self._reader_task = asyncio.create_task(self._async_receive_loop())
        self._keepalive_task = asyncio.create_task(self._async_keepalive_loop())
        _LOGGER.debug("Orbweb %s state=connected", self._log_context)

    def _on_local_client(
        self,
        remote_port: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._closed:
            writer.close()
            return
        request_id = self._allocate_request_id()
        stream = _MappedStream(
            _StreamRoute(request_id, self.local_port(remote_port), remote_port),
            reader,
            writer,
            asyncio.get_running_loop().time(),
        )
        self._streams[request_id] = stream
        task = asyncio.create_task(self._async_run_local_stream(stream))
        self._local_tasks.add(task)
        task.add_done_callback(self._local_task_done)
        _LOGGER.debug(
            "Orbweb %s request=%d remote_port=%d state=open active=%d",
            self._log_context,
            request_id,
            remote_port,
            len(self._streams),
        )

    def _allocate_request_id(self) -> int:
        for _ in range(0x80000000):
            request_id = self._next_request_id
            self._next_request_id = (request_id + 1) & 0x7FFFFFFF
            if request_id not in self._streams:
                self._retired_streams.pop(request_id, None)
                return request_id
        raise RuntimeError("Orbweb tunnel request ID space is exhausted")

    def _local_task_done(self, task: asyncio.Task[None]) -> None:
        self._local_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self._fail(error)

    async def _async_run_local_stream(self, stream: _MappedStream) -> None:
        route = stream.route
        try:
            await self._async_send_packet(
                MappingAnnouncement(
                    route.local_port, route.remote_port, route.request_id
                ).packet()
            )
            forwarding = asyncio.create_task(self._async_forward_local(stream))
            stream.delivery = delivery = asyncio.create_task(
                self._async_deliver_local(stream)
            )
            if stream.reason is not None:
                delivery.cancel()
            tasks = (forwarding, delivery)
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if done == {forwarding} and forwarding.result() is None:
                    await asyncio.wait((delivery,))
                    done.add(delivery)
                for task in done:
                    if not task.cancelled():
                        reason = task.result()
                        if reason is not None:
                            stream.reason = stream.reason or reason
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            if not self._closed and not route.remote_disconnect:
                try:
                    stream.writer.close()
                except OSError as err:
                    stream.reason = f"local_close_{type(err).__name__}"
                route.local_disconnect_pending = True
                await self._async_send_control(
                    route, TunnelOperation.DISCONNECT_REQUEST
                )
        except Exception as err:
            self._fail(err)
        finally:
            self._retire_stream(stream)
            await _async_close_writer(stream.writer, timeout=LOCAL_CLOSE_TIMEOUT)

    async def _async_forward_local(self, stream: _MappedStream) -> str | None:
        sequence = 0
        while not stream.route.remote_disconnect:
            try:
                data = await stream.reader.read(DEFAULT_STREAM_CHUNK_SIZE)
            except OSError as err:
                return f"local_read_{type(err).__name__}"
            if not data:
                return "local_eof"
            if stream.route.remote_disconnect:
                # Let the delivery task finish writing queued data before EOF.
                return None
            await self._async_send_packet(
                encode_tunnel_packet(
                    self._header(stream.route, sequence), data, self._cipher
                )
            )
            sequence += 1
            stream.bytes_sent += len(data)
        return None

    async def _async_deliver_local(self, stream: _MappedStream) -> str:
        try:
            while (data := await stream.pending.get()) is not None:
                stream.pending_bytes -= len(data)
                stream.writer.write(data)
                async with asyncio.timeout(LOCAL_DRAIN_TIMEOUT):
                    await stream.writer.drain()
        except OSError as err:
            return f"local_write_{type(err).__name__}"
        return "remote_disconnect"

    async def _async_receive_loop(self) -> None:
        try:
            while not self._closed:
                packet = await async_read_packet(self._reader)
                if packet.command == OrbwebCommand.TUNNEL_KEEPALIVE:
                    if packet.payload:
                        raise OrbwebProtocolError(
                            "Tunnel keepalive payload must be empty"
                        )
                    self._received_keepalives += 1
                    self._missed_keepalives = 0
                    continue
                if packet.command != OrbwebCommand.TUNNEL_DATA:
                    raise OrbwebProtocolError(
                        f"Unexpected established-tunnel command: 0x{packet.command:x}"
                    )
                frame = decode_tunnel_packet(packet, self._cipher)
                self._received_tunnel_frames += 1
                self._last_received_frame = (
                    frame.header.request_id,
                    frame.header.operation,
                    len(frame.payload),
                )
                await self._async_dispatch_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._fail(err)

    async def _async_dispatch_frame(self, frame: TunnelFrame) -> None:
        header = frame.header
        stream = self._streams.get(header.request_id)
        route = (
            stream.route
            if stream is not None
            else self._retired_streams.get(header.request_id)
        )
        if route is None:
            raise OrbwebProtocolError("Tunnel data references an unknown request")
        if (
            header.role != TunnelStreamRole.CONNECTOR
            or header.local_port != route.remote_port
            or header.remote_port != route.local_port
        ):
            raise OrbwebProtocolError("Tunnel data does not match its mapping")

        if header.operation >= 0:
            if header.operation != route.receive_sequence:
                raise OrbwebProtocolError("Tunnel data sequence is not contiguous")
            route.receive_sequence += 1
            if (
                stream is not None
                and stream.reason is None
                and not route.remote_disconnect
            ):
                self._queue_local_data(stream, frame.payload)
            return

        if frame.payload:
            raise OrbwebProtocolError(
                "Tunnel disconnect control contains application data"
            )
        operation = TunnelOperation(header.operation)
        if operation == TunnelOperation.DISCONNECT_REQUEST:
            first_request = not route.remote_disconnect
            route.remote_disconnect = True
            await self._async_send_control(route, TunnelOperation.DISCONNECT_RESPONSE)
            if first_request and stream is not None:
                # Deliver preceding bytes before closing the local socket.
                stream.pending.put_nowait(None)
        elif (
            operation == TunnelOperation.DISCONNECT_RESPONSE
            and route.local_disconnect_pending
        ):
            route.local_disconnect_pending = False
            await self._async_send_control(route, TunnelOperation.DISCONNECT_CONFIRM)

    def _queue_local_data(self, stream: _MappedStream, data: bytes) -> None:
        if not data:
            return
        stream.bytes_received += len(data)
        if stream.first_data_ms is None:
            stream.first_data_ms = round(
                (asyncio.get_running_loop().time() - stream.started_at) * 1000, 1
            )
            _LOGGER.debug(
                "Orbweb %s request=%d first_data_ms=%s",
                self._log_context,
                stream.route.request_id,
                stream.first_data_ms,
            )
        if (
            stream.pending_bytes + len(data) > MAX_PENDING_BYTES
            or stream.pending.qsize() >= MAX_PENDING_FRAMES
        ):
            stream.reason = "local_backpressure"
            if stream.delivery is not None:
                stream.delivery.cancel()
            return
        stream.pending_bytes += len(data)
        stream.pending.put_nowait(data)

    async def _async_keepalive_loop(self) -> None:
        try:
            await asyncio.sleep(self._keepalive_initial_delay)
            while not self._closed:
                await self._async_send_packet(
                    BasePacket(OrbwebCommand.TUNNEL_KEEPALIVE)
                )
                self._missed_keepalives += 1
                if self._missed_keepalives > MAX_MISSED_KEEPALIVES:
                    raise TimeoutError("Orbweb tunnel keepalive timed out")
                await asyncio.sleep(self._keepalive_interval)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._fail(err)

    async def _async_send_control(
        self,
        route: _StreamRoute,
        operation: TunnelOperation,
    ) -> None:
        await self._async_send_packet(
            encode_tunnel_packet(
                self._header(route, operation),
                b"",
                self._cipher,
            )
        )

    async def _async_send_packet(self, packet: BasePacket) -> None:
        async with self._write_lock:
            try:
                async with asyncio.timeout(TUNNEL_WRITE_TIMEOUT):
                    await async_write_packet(self._writer, packet)
            except OSError as err:
                self._fail(err)
                raise
        if packet.command == OrbwebCommand.TUNNEL_KEEPALIVE:
            self._sent_keepalives += 1
        elif packet.command == OrbwebCommand.TUNNEL_DATA:
            self._sent_tunnel_frames += 1

    @staticmethod
    def _header(
        route: _StreamRoute,
        operation: int,
    ) -> TunnelHeader:
        return TunnelHeader(
            route.request_id,
            int(operation),
            TunnelStreamRole.LISTENER,
            route.local_port,
            route.remote_port,
        )

    def _retire_stream(self, stream: _MappedStream) -> None:
        route = stream.route
        self._streams.pop(route.request_id, None)
        if not self._closed:
            if len(self._retired_streams) >= MAX_RETIRED_STREAMS:
                self._retired_streams.pop(next(iter(self._retired_streams)))
            self._retired_streams[route.request_id] = route
        reason = stream.reason or "tunnel_closed"
        local_error = reason.startswith(
            ("local_read_", "local_write_", "local_close_")
        ) or (reason == "local_backpressure")
        _LOGGER.debug(
            "Orbweb %s request=%d remote_port=%d state=closed reason=%s "
            "error_scope=%s bytes_to_camera=%d bytes_from_camera=%d active=%d",
            self._log_context,
            route.request_id,
            route.remote_port,
            reason,
            "local_client" if local_error else "none",
            stream.bytes_sent,
            stream.bytes_received,
            len(self._streams),
        )

    def _fail(self, error: BaseException) -> None:
        if self._closed or self._terminal_error is not None:
            return
        self._terminal_error = error
        if isinstance(error, TimeoutError):
            scope = "timeout"
        elif isinstance(error, OrbwebProtocolError):
            scope = "protocol"
        else:
            scope = "remote_transport"
        last_request, last_operation, last_size = self._last_received_frame or (
            None,
            None,
            None,
        )
        _LOGGER.warning(
            "Orbweb %s state=failed error_scope=%s error=%s active=%d "
            "last_request=%s last_operation=%s last_size=%s",
            self._log_context,
            scope,
            type(error).__name__,
            len(self._streams),
            last_request,
            last_operation,
            last_size,
        )
        self._begin_close()

    def _begin_close(self) -> asyncio.Task[None]:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._async_close())
        return self._close_task

    async def async_close(self) -> None:
        """Close the local endpoints, mapped streams, and owned tunnel socket."""
        await asyncio.shield(self._begin_close())

    async def _async_close(self) -> None:
        servers = tuple(self._servers.values())
        self._servers.clear()
        for server in servers:
            server.close()

        streams = tuple(self._streams.values())
        tasks = (
            *self._local_tasks,
            *(
                task
                for task in (self._reader_task, self._keepalive_task)
                if task is not None
            ),
        )
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._streams.clear()
        self._retired_streams.clear()
        # A task cancelled before its first turn never enters its cleanup.
        await asyncio.gather(
            *(
                _async_close_writer(stream.writer, timeout=LOCAL_CLOSE_TIMEOUT)
                for stream in streams
            ),
            return_exceptions=True,
        )
        await asyncio.gather(
            *(server.wait_closed() for server in servers), return_exceptions=True
        )
        await _async_close_writer(self._writer, timeout=LOCAL_CLOSE_TIMEOUT)
        age = (
            asyncio.get_running_loop().time() - self._started_at
            if self._started_at is not None
            else 0
        )
        _LOGGER.debug(
            "Orbweb %s state=closed age=%.1fs keepalive_tx=%d keepalive_rx=%d "
            "frame_tx=%d frame_rx=%d",
            self._log_context,
            age,
            self._sent_keepalives,
            self._received_keepalives,
            self._sent_tunnel_frames,
            self._received_tunnel_frames,
        )

    async def __aenter__(self) -> OrbwebPortMapping:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.async_close()


async def async_open_port_mapping(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    cipher: TunnelCipher,
    *,
    remote_port: int = DEFAULT_REMOTE_RTSP_PORT,
    additional_remote_ports: tuple[int, ...] = (),
    host: str = "127.0.0.1",
    port: int = 0,
    server_factory: ServerFactory = asyncio.start_server,
    keepalive_initial_delay: float = DEFAULT_KEEPALIVE_INITIAL_DELAY,
    keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
    log_context: str | None = None,
) -> OrbwebPortMapping:
    """Bind safe loopback endpoints and take ownership of the tunnel socket."""
    normalized_host = _validate_loopback_host(host)
    if not 0 <= port <= 0xFFFF:
        raise ValueError("Local mapping port must be between 0 and 65535")
    remote_ports = (remote_port, *additional_remote_ports)
    normalized_remote_ports = tuple(
        _validate_port(value, "remote") for value in remote_ports
    )
    if len(set(normalized_remote_ports)) != len(normalized_remote_ports):
        raise ValueError("Orbweb remote mapping ports must be unique")
    mapping = OrbwebPortMapping(
        reader,
        writer,
        cipher,
        remote_port=remote_port,
        keepalive_initial_delay=keepalive_initial_delay,
        keepalive_interval=keepalive_interval,
        log_context=log_context,
    )
    servers: dict[int, Any] = {}
    local_ports: dict[int, int] = {}
    try:
        for current_remote_port in normalized_remote_ports:
            server = await server_factory(
                partial(mapping._on_local_client, current_remote_port),
                host=normalized_host,
                port=port if current_remote_port == remote_port else 0,
            )
            servers[current_remote_port] = server
            local_ports[current_remote_port] = _server_port(server)
        mapping._start(servers, normalized_host, local_ports)
        return mapping
    except BaseException:
        if not mapping._servers:
            for server in servers.values():
                server.close()
            for server in servers.values():
                await server.wait_closed()
        await mapping.async_close()
        raise


def _server_port(server: Any) -> int:
    sockets = getattr(server, "sockets", None)
    if not sockets:
        raise RuntimeError("Loopback server exposes no listening socket")
    ports = {socket.getsockname()[1] for socket in sockets}
    if len(ports) != 1:
        raise RuntimeError("Loopback server did not bind exactly one TCP port")
    return _validate_port(ports.pop(), "local")


def _validate_loopback_host(host: str) -> str:
    try:
        address = IPv4Address(host)
    except ValueError as err:
        raise ValueError("Local mapping host must be an IPv4 address") from err
    if not address.is_loopback:
        raise ValueError("Local mapping host must be loopback-only")
    return str(address)


def _validate_port(port: int, label: str) -> int:
    if not 1 <= port <= 0xFFFF:
        raise ValueError(f"Orbweb {label} port must be between 1 and 65535")
    return port


def _validate_delay(value: float, label: str) -> float:
    if value <= 0:
        raise ValueError(f"Orbweb {label} delay must be positive")
    return value


async def _async_close_writer(writer: asyncio.StreamWriter, *, timeout: float) -> None:
    try:
        if not writer.is_closing():
            writer.close()
        async with asyncio.timeout(timeout):
            await writer.wait_closed()
    except TimeoutError:
        writer.transport.abort()
    except asyncio.CancelledError:
        writer.transport.abort()
        raise
    except OSError:
        pass

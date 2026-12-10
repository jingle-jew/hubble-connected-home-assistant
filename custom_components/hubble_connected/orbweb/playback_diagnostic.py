"""Passive, bounded RTSP observation for an explicitly selected 0864 route.

Never opens a socket, changes playback, or exports protocol text or media.
Only interleaved RTP with a uniquely negotiated SDP video track is evidence.
"""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from time import monotonic
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

BUILD = "0864-diagnostic-03"
WINDOW_SECONDS = 120
ATTEMPT_SECONDS = 35
MAX_ATTEMPTS = 48
MAX_HEADER = 16384
MAX_BODY = 65536
MAX_PENDING = 32
MAX_EVENTS = 32
METHODS = ("DESCRIBE", "SETUP", "PLAY")


class ObservationLimit(Exception):
    """Unsupported framing or an observation resource limit."""


def _headers(header):
    lines = header.split(b"\r\n")
    fields = {}
    for line in lines[1:]:
        key, sep, value = line.partition(b":")
        if not sep or not key:
            raise ObservationLimit
        key = key.lower()
        if key in fields and key in {
            b"content-length",
            b"cseq",
            b"transport",
            b"content-base",
            b"content-location",
            b"content-type",
        }:
            raise ObservationLimit
        fields[key] = value.strip()
    return lines[0], fields


def _number(value, maximum):
    if not value or len(value) > 10 or not value.isdigit():
        raise ObservationLimit
    result = int(value)
    if result > maximum:
        raise ObservationLimit
    return result


class Framer:
    """Consume complete RTSP messages and interleaved frames from TCP fragments."""

    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data, message, packet):
        # A read may contain multiple messages; retained partial state is bounded.
        if (
            len(data) > MAX_BODY
            or len(self.buffer) + len(data) > 2 * MAX_BODY + MAX_HEADER
        ):
            raise ObservationLimit
        self.buffer.extend(data)
        while self.buffer:
            if self.buffer[0] == 36:  # RTSP interleaved '$' framing
                if len(self.buffer) < 4:
                    return
                length = int.from_bytes(self.buffer[2:4], "big")
                if len(self.buffer) < 4 + length:
                    return
                channel = self.buffer[1]
                packet(channel, bytes(self.buffer[4 : 4 + length]))
                del self.buffer[: 4 + length]
                continue
            end = self.buffer.find(b"\r\n\r\n")
            if end < 0:
                if len(self.buffer) > MAX_HEADER:
                    raise ObservationLimit
                return
            if end > MAX_HEADER:
                raise ObservationLimit
            first, fields = _headers(bytes(self.buffer[:end]))
            length = _number(fields.get(b"content-length", b"0"), MAX_BODY)
            size = end + 4 + length
            if len(self.buffer) < size:
                return
            body = bytes(self.buffer[end + 4 : size])
            del self.buffer[:size]
            message(first, fields, body)


def _uri_key(uri):
    """Match control paths, not proxy vs camera hostname or credentials."""
    parts = urlsplit(uri.decode("ascii"))
    if parts.scheme.lower() != "rtsp" or not parts.netloc or not parts.path:
        return None
    return parts.path, parts.query


def _tracks(body, base):
    """Match media controls, excluding auxiliary video PTs (RTX/FEC)."""
    result = {}
    section = []
    sections = []
    for line in body.splitlines():
        if line.startswith(b"m="):
            section = [line]
            sections.append(section)
        elif section:
            section.append(line)
    if len(sections) > 16:
        raise ObservationLimit
    for section in sections:
        fields = section[0][2:].split()
        if len(fields) < 4 or fields[2] not in {b"RTP/AVP", b"RTP/AVP/TCP"}:
            continue
        kind = (
            fields[0].decode("ascii")
            if fields[0] in {b"video", b"audio"}
            else "unknown"
        )
        advertised = {_number(pt, 127) for pt in fields[3:]}
        payloads = advertised
        if kind == "video":
            # Static RTP video payload types and explicit dynamic codec mappings.
            payloads = advertised & {25, 26, 28, 31, 32, 34}
            for line in section[1:]:
                match = re.fullmatch(
                    rb"a=rtpmap:(\d{1,3}) ([A-Za-z0-9_-]+)/\d+(?:/\d+)?", line
                )
                if match and match[2].upper() in {
                    b"H264",
                    b"H265",
                    b"HEVC",
                    b"VP8",
                    b"VP9",
                    b"AV1",
                    b"JPEG",
                    b"MP4V-ES",
                    b"H261",
                    b"H263",
                    b"H263-1998",
                    b"H263-2000",
                    b"MPV",
                }:
                    pt = _number(match[1], 127)
                    if pt in advertised:
                        payloads.add(pt)
        controls = [
            line[len(b"a=control:") :].strip()
            for line in section[1:]
            if line.startswith(b"a=control:")
        ]
        if len(controls) != 1 or controls[0] in {b"", b"*"}:
            continue
        key = _uri_key(
            urljoin(base.decode("ascii"), controls[0].decode("ascii")).encode("ascii")
        )
        if key is not None:
            result[key] = (kind, frozenset(payloads)) if key not in result else None
    return result


def _interleaved(transport):
    """Accept only an explicit RTP/AVP/TCP pair in the SETUP response."""
    if b"," in transport:
        return None
    parts = [part.strip().lower() for part in transport.split(b";")]
    if parts[0] != b"rtp/avp/tcp":
        return None
    values = [part for part in parts[1:] if part.startswith(b"interleaved=")]
    if len(values) != 1:
        return None
    match = re.fullmatch(rb"interleaved=(\d{1,3})-(\d{1,3})", values[0])
    if not match:
        return None
    rtp, rtcp = map(int, match.groups())
    return (rtp, rtcp) if rtp != rtcp and max(rtp, rtcp) <= 255 else None


def _transport_mode(value):
    """Classify one transport without retaining any header values."""
    parts = [part.strip().lower() for part in value.split(b";")]
    interleaved = any(
        part.split(b"=", 1)[0].strip() == b"interleaved" for part in parts[1:]
    )
    if parts[0] == b"rtp/avp/tcp":
        if _interleaved(value) is not None:
            return "tcp_interleaved"
        return "unknown" if interleaved else "tcp_without_interleaving"
    if parts[0] in {b"rtp/avp", b"rtp/avp/udp"} and not interleaved:
        return "udp"
    return "unknown"


def _transport_offers(value):
    """Retain only bounded, distinct categories; never infer quoted lists."""
    if not value or (b'"' in value and b"," in value):
        return ["unknown"]
    return list(dict.fromkeys(_transport_mode(item) for item in value.split(b",")))


def _rtp_video(packet, payloads):
    """Check RTP structure and negotiated PT, not merely bytes or an RTCP frame."""
    if len(packet) < 13 or packet[0] >> 6 != 2:
        return False
    pt = packet[1] & 127
    # Avoid ambiguous RTP/RTCP packet-type overlap (RFC 5761).
    if pt not in payloads or 64 <= pt <= 95:
        return False
    offset = 12 + 4 * (packet[0] & 15)
    if offset > len(packet):
        return False
    if packet[0] & 16:
        if offset + 4 > len(packet):
            return False
        offset += 4 + 4 * int.from_bytes(packet[offset + 2 : offset + 4], "big")
    end = len(packet)
    if packet[0] & 32:
        padding = packet[-1]
        if padding == 0 or padding > end - offset:
            return False
        end -= padding
    return offset < end


class PlaybackAttempt:
    """One existing TCP reader connection; no extra playback activity."""

    def __init__(self, number, alias, *, clock=monotonic):
        self.clock = clock
        self.started = clock()
        self.active = True
        self.timer = None
        self.pending = {}
        self.last_event = None
        self.tracks = {}
        self.track_source = "no_describe_sdp"
        self.play_accepted = False
        self.channels = {}
        self.occupied_channels = set()
        self.framers = (Framer(), Framer())
        self.report = {
            "attempt": number,
            "reader": "not_observable",
            "camera_alias": alias,
            "tunnel": {"state": "not_ready", "ready_ms": None, "failures": []},
            "proxy_connected_ms": None,
            "rtsp": {method: [] for method in METHODS},
            "observation": "complete_so_far",
            "video_transport": "not_observed",
            "first_video_packet_ms": None,
            "first_video_packet": "not_observable",
            "first_image": "not_observable",
            "post_play_interleaved": {
                "frames": 0,
                "verified_video_rtp": 0,
                "other_or_unclassified": 0,
            },
            "last_stage": "reader_connected",
            "stop_reason": None,
            "duration_ms": None,
            "outcome": "in_progress",
        }

    def ms(self):
        return max(0, round((self.clock() - self.started) * 1000))

    def tunnel_ready(self):
        if self.active:
            tunnel = self.report["tunnel"]
            tunnel["state"] = "ready"
            if tunnel["ready_ms"] is None:
                tunnel["ready_ms"] = self.ms()
            self.report["last_stage"] = "tunnel_ready"

    def tunnel_failed(self, scope):
        if self.active:
            tunnel = self.report["tunnel"]
            if tunnel["state"] != "ready":
                tunnel["state"] = "not_ready"
            if len(tunnel["failures"]) < 3:
                tunnel["failures"].append(
                    {
                        "elapsed_ms": self.ms(),
                        "scope": scope
                        if scope
                        in {
                            "authentication",
                            "timeout",
                            "protocol",
                            "rendezvous",
                            "transport",
                        }
                        else "unknown",
                    }
                )

    def proxy_connected(self):
        if self.active:
            self.report["proxy_connected_ms"] = self.ms()
            self.report["last_stage"] = "proxy_connected"

    def _discard_parser(self):
        self.pending.clear()
        self.tracks.clear()
        self.channels.clear()
        self.occupied_channels.clear()
        for framer in self.framers:
            framer.buffer.clear()

    def feed(self, from_camera, data):
        if not self.active or self.report["observation"] != "complete_so_far":
            return
        try:
            self.framers[int(from_camera)].feed(
                data,
                self._response if from_camera else self._request,
                self._packet if from_camera else lambda *_: None,
            )
        except Exception:  # noqa: BLE001 - observation must never break the relay
            self.report["observation"] = "framing_or_limit_unobservable"
            self._discard_parser()

    def _request(self, first, fields, _body):
        match = re.fullmatch(rb"([A-Z_]+) ([^ ]+) RTSP/1\.[01]", first)
        if not match:
            raise ObservationLimit
        cseq = _number(fields.get(b"cseq"), 2**31 - 1)
        method = match[1].decode("ascii")
        uri = match[2]
        if cseq in self.pending or len(self.pending) >= MAX_PENDING:
            raise ObservationLimit
        event = None
        track = None
        if method in METHODS:
            if sum(map(len, self.report["rtsp"].values())) >= MAX_EVENTS:
                raise ObservationLimit
            if method == "SETUP":
                key = _uri_key(uri)
                track = self.tracks.get(key)
            event = {"request_ms": self.ms(), "status": None, "response_ms": None}
            if method == "SETUP":
                event.update(
                    track=track[0] if track else "unknown",
                    track_match=(
                        "matched"
                        if track
                        else "ambiguous_control_uri"
                        if key in self.tracks
                        else "no_usable_control_uri"
                        if self.track_source == "sdp_parsed"
                        and (key is None or not self.tracks)
                        else "unmatched_control_uri"
                        if self.track_source == "sdp_parsed"
                        else self.track_source
                    ),
                    requested_transport=_transport_offers(
                        fields.get(b"transport", b"")
                    ),
                    selected_transport=None,
                )
            self.report["rtsp"][method].append(event)
            self.last_event = event
            self.report["last_stage"] = method.lower() + "_sent"
        # Only DESCRIBE needs the URI for resolving relative SDP controls.
        self.pending[cseq] = (
            method,
            uri if method == "DESCRIBE" else b"",
            track,
            event,
        )

    def _response(self, first, fields, body):
        match = re.fullmatch(rb"RTSP/1\.[01] ([1-5][0-9]{2})(?: .*)?", first)
        if not match:
            # A camera can also send server-initiated RTSP requests; do not guess.
            raise ObservationLimit
        cseq = _number(fields.get(b"cseq"), 2**31 - 1)
        status = int(match[1])
        pending = self.pending.get(cseq)
        if pending is None:
            raise ObservationLimit
        if status < 200:
            return
        method, uri, track, event = self.pending.pop(cseq)
        if event is not None:
            event.update(status=status, response_ms=self.ms())
            self.report["last_stage"] = method.lower() + "_response"
        if not 200 <= status < 300:
            return
        if method == "DESCRIBE":
            self.tracks.clear()
            self.track_source = "no_describe_sdp"
            if (
                fields.get(b"content-type", b"").split(b";", 1)[0].lower()
                == b"application/sdp"
            ):
                base = (
                    fields.get(b"content-base")
                    or fields.get(b"content-location")
                    or uri
                )
                self.track_source = "sdp_parsed"
                self.tracks = _tracks(
                    body,
                    urljoin(uri.decode("ascii"), base.decode("ascii")).encode("ascii"),
                )
        elif method == "PLAY":
            self.play_accepted = True
        elif method == "SETUP":
            transport = fields.get(b"transport", b"")
            event["selected_transport"] = (
                _transport_mode(transport)
                if transport and b"," not in transport
                else "unknown"
            )
            pair = _interleaved(transport)
            if pair is None:
                if track and track[0] == "video":
                    self.report["video_transport"] = "not_observable"
                return
            if any(channel in self.occupied_channels for channel in pair):
                # Cannot attribute an overlapping/reused channel conservatively.
                self.channels.clear()
                self.report["video_transport"] = "not_observable"
                raise ObservationLimit
            self.occupied_channels.update(pair)
            if track and track[0] == "video":
                if track[1]:
                    self.channels[pair[0]] = track[1]
                    self.report["video_transport"] = "interleaved_rtp"
                else:
                    self.report["video_transport"] = "not_observable"

    def _packet(self, channel, packet):
        video = channel in self.channels and _rtp_video(packet, self.channels[channel])
        if self.play_accepted:
            counts = self.report["post_play_interleaved"]
            counts["frames"] += 1
            counts["verified_video_rtp" if video else "other_or_unclassified"] += 1
        if self.report["first_video_packet_ms"] is None and video:
            self.report["first_video_packet_ms"] = self.ms()
            self.report["first_video_packet"] = "observed"
            self.report["last_stage"] = "video_packet_received"

    def stop(self, reason):
        if not self.active:
            return
        self.active = False
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        r = self.report
        r["duration_ms"] = self.ms()
        r["stop_reason"] = (
            reason
            if reason
            in {
                "client_closed",
                "upstream_closed",
                "both_closed",
                "relay_error",
                "connection_failed",
                "cancelled",
                "attempt_deadline",
                "window_deadline",
                "unloaded",
            }
            else "unknown"
        )
        if r["observation"] == "complete_so_far":
            r["observation"] = (
                "partial_message_at_stop"
                if any(f.buffer for f in self.framers)
                else "complete_observed_bytes"
            )
        play = r["rtsp"]["PLAY"]
        play_accepted = any(
            e["status"] is not None and 200 <= e["status"] < 300 for e in play
        )
        # Missing video is meaningful only with a negotiated video RTP channel
        # and no parser loss. TCP bytes / audio / RTCP never count as video.
        if r["first_video_packet_ms"] is not None:
            r["outcome"] = "video_packet_received"
        else:
            observable = (
                bool(self.channels) and r["observation"] == "complete_observed_bytes"
            )
            r["first_video_packet"] = "not_observed" if observable else "not_observable"
            if r["tunnel"]["state"] != "ready":
                r["outcome"] = (
                    "tunnel_unavailable"
                    if r["tunnel"]["state"] == "not_ready"
                    else "tunnel_not_observed"
                )
            elif r["proxy_connected_ms"] is None:
                r["outcome"] = "proxy_unavailable"
            elif play_accepted:
                r["outcome"] = (
                    "play_accepted_no_video"
                    if observable
                    else "play_accepted_video_unobservable"
                )
            else:
                last = self.last_event
                # A 401 can be a normal challenge; report actual final status,
                # never infer permanent rejection from an earlier challenge.
                r["outcome"] = (
                    "negotiation_not_accepted"
                    if last and last["status"] is not None and last["status"] >= 300
                    else "negotiation_incomplete"
                )
        r["stage_observation"] = {
            method: (
                "observed"
                if events
                else "not_observed"
                if r["observation"] == "complete_observed_bytes"
                and r["proxy_connected_ms"] is not None
                else "not_observable"
            )
            for method, events in r["rtsp"].items()
        }
        for events in r["rtsp"].values():
            for event in events:
                event["response_observation"] = (
                    "observed"
                    if event["status"] is not None
                    else "not_observed"
                    if r["observation"] == "complete_observed_bytes"
                    else "not_observable"
                )
        self._discard_parser()


class PlaybackCapture:
    """One opt-in window per mapping pool; retain at most one redacted report."""

    def __init__(self):
        self.route = None
        self.report = None
        self.attempts = []
        self.timer = None
        self.started = 0.0

    def arm(self, key, port, alias):
        if self.route is not None:
            raise RuntimeError("Observation already armed")
        if not re.fullmatch(r"CAM-[0-9a-f]{10}", alias):
            alias = f"CAM-{uuid4().hex[:10]}"
        self.route = (key, port)
        self.attempts = []
        self.started = monotonic()
        self.report = {
            "build": BUILD,
            "camera_alias": alias,
            "session": uuid4().hex[:12],
            "window_seconds": WINDOW_SECONDS,
            "attempt_limit": MAX_ATTEMPTS,
            "state": "armed",
            "attempts": [],
            "omitted_connections": 0,
            "first_image": "not_observable",
        }
        self.timer = asyncio.get_running_loop().call_later(
            WINDOW_SECONDS, self.finish, "window_deadline"
        )
        return self.snapshot()

    def begin(self, key, port):
        if self.route != (key, port):
            return None
        if len(self.attempts) >= MAX_ATTEMPTS:
            self.report["omitted_connections"] += 1
            return None
        attempt = PlaybackAttempt(len(self.attempts) + 1, self.report["camera_alias"])
        attempt.report["started_ms"] = round((monotonic() - self.started) * 1000)
        self.attempts.append(attempt)
        self.report["attempts"].append(attempt.report)
        attempt.timer = asyncio.get_running_loop().call_later(
            ATTEMPT_SECONDS, attempt.stop, "attempt_deadline"
        )
        return attempt

    def finish(self, reason="unloaded"):
        if self.route is None:
            return
        self.route = None
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        for attempt in self.attempts:
            attempt.stop(reason)
        self.attempts.clear()
        self.report["state"] = reason
        self.report["duration_ms"] = round((monotonic() - self.started) * 1000)

    def snapshot(self):
        return deepcopy(self.report)

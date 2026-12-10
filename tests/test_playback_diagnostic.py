"""Passive playback evidence: synthetic RTSP, no account or physical camera."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

PACKAGE = "hubble_playback_test"
package = ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).parents[1] / "custom_components" / "hubble_connected")
]
sys.modules[PACKAGE] = package
diag = importlib.import_module(f"{PACKAGE}.orbweb.playback_diagnostic")
pool = importlib.import_module(f"{PACKAGE}.orbweb.pool")

ALIAS = "CAM-0123456789"
URI = b"rtsp://private-user:private-password@192.0.2.10:9999/blinkhd"
SDP = (
    b"v=0\r\ns=private-session\r\nm=video 0 RTP/AVP 96 97\r\n"
    b"a=rtpmap:96 H264/90000\r\na=rtpmap:97 rtx/90000\r\na=control:trackID=0\r\n"
    b"m=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=control:trackID=1\r\n"
)


def request(method, cseq, uri=URI, extra=b""):
    return (
        method.encode()
        + b" "
        + uri
        + b" RTSP/1.0\r\nCSeq: "
        + str(cseq).encode()
        + b"\r\nAuthorization: Basic private-auth\r\n"
        + extra
        + b"\r\n"
    )


def response(cseq, status=200, extra=b"", body=b""):
    return (
        b"RTSP/1.0 "
        + str(status).encode()
        + b" private-reason\r\nCSeq: "
        + str(cseq).encode()
        + b"\r\nSession: private-session\r\n"
        + extra
        + b"Content-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )


def framed(channel, data):
    return b"$" + bytes([channel]) + len(data).to_bytes(2, "big") + data


def rtp(pt, payload=b"private-media"):
    return bytes([0x80, pt]) + b"\x00" * 10 + payload


def exchange(a, method, n, status=200, uri=URI, headers=b"", body=b""):
    # Split at arbitrary TCP boundaries, including inside headers and SDP.
    for direction, data in (
        (False, request(method, n, uri)),
        (True, response(n, status, headers, body)),
    ):
        for offset in range(0, len(data), 7):
            a.feed(direction, data[offset : offset + 7])


def negotiate(a, *, transport=b"RTP/AVP/TCP;unicast;interleaved=0-1", sdp=SDP):
    a.tunnel_ready()
    a.proxy_connected()
    exchange(a, "OPTIONS", 1)
    exchange(a, "DESCRIBE", 2, 401)
    exchange(
        a,
        "DESCRIBE",
        3,
        headers=b"Content-Type: application/sdp\r\nContent-Base: "
        + b"rtsp://192.0.2.20/blinkhd/\r\n",
        body=sdp,
    )
    exchange(
        a,
        "SETUP",
        4,
        uri=URI + b"/trackID=0",
        headers=b"Transport: " + transport + b"\r\n",
    )
    exchange(
        a,
        "SETUP",
        5,
        uri=URI + b"/trackID=1",
        headers=b"Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\n",
    )
    exchange(a, "PLAY", 6)


class PlaybackEvidenceTests(unittest.TestCase):
    def test_tunnel_unavailable(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        a.tunnel_failed("timeout")
        a.tunnel_failed("rendezvous")
        a.stop("connection_failed")
        self.assertEqual(a.report["outcome"], "tunnel_unavailable")
        self.assertEqual(a.report["tunnel"]["state"], "not_ready")
        self.assertEqual(a.report["stage_observation"]["DESCRIBE"], "not_observable")

    def test_negotiation_refused(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        a.tunnel_ready()
        a.proxy_connected()
        exchange(a, "DESCRIBE", 1, 404)
        a.stop("upstream_closed")
        self.assertEqual(a.report["outcome"], "negotiation_not_accepted")
        self.assertEqual(a.report["rtsp"]["DESCRIBE"][0]["status"], 404)
        self.assertEqual(a.report["stage_observation"]["PLAY"], "not_observed")

    def test_play_accepted_but_only_audio_control_and_auxiliary_video(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        negotiate(a)
        a.feed(
            True,
            framed(2, rtp(8))
            + framed(1, rtp(96))
            + framed(0, rtp(97))
            + framed(0, bytes([0x80, 200]) + b"\0" * 26),
        )
        a.stop("client_closed")
        self.assertEqual(a.report["outcome"], "play_accepted_no_video")
        self.assertEqual(a.report["first_video_packet"], "not_observed")
        self.assertEqual(a.report["first_image"], "not_observable")
        self.assertEqual(
            a.report["post_play_interleaved"],
            {"frames": 4, "verified_video_rtp": 0, "other_or_unclassified": 4},
        )
        self.assertEqual(
            [e["status"] for e in a.report["rtsp"]["DESCRIBE"]], [401, 200]
        )
        self.assertEqual(
            [e["track"] for e in a.report["rtsp"]["SETUP"]], ["video", "audio"]
        )

    def test_video_received_fragmented_and_report_redacted(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        negotiate(a)
        packet = framed(0, rtp(96))
        a.feed(True, packet[:3])
        self.assertIsNone(a.report["first_video_packet_ms"])
        a.feed(True, packet[3:])
        a.stop("client_closed")
        self.assertEqual(a.report["outcome"], "video_packet_received")
        self.assertEqual(a.report["post_play_interleaved"]["verified_video_rtp"], 1)
        self.assertEqual(a.report["first_video_packet"], "observed")
        self.assertIsNotNone(a.report["first_video_packet_ms"])
        self.assertEqual(a.report["first_image"], "not_observable")
        serialized = json.dumps(a.report)
        for secret in (
            "private",
            "192.0.2.",
            "rtsp://",
            "Authorization",
            "trackID",
            "H264",
        ):
            self.assertNotIn(secret, serialized)
        self.assertFalse(a.pending)
        self.assertFalse(a.tracks)
        self.assertTrue(all(not f.buffer for f in a.framers))

    def test_udp_and_unknown_dynamic_payload_not_observable(self):
        for transport, sdp in (
            (b"RTP/AVP;unicast;client_port=5000-5001", SDP),
            (b"RTP/AVP/TCP;interleaved=0-1", SDP.replace(b"H264", b"unknown")),
        ):
            with self.subTest(transport=transport):
                a = diag.PlaybackAttempt(1, ALIAS)
                negotiate(a, transport=transport, sdp=sdp)
                a.feed(True, framed(0, rtp(96)))
                a.stop("client_closed")
                self.assertEqual(
                    a.report["outcome"], "play_accepted_video_unobservable"
                )
                self.assertEqual(a.report["first_video_packet"], "not_observable")

    def test_transport_reported_even_when_track_is_unknown(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        a.tunnel_ready()
        a.proxy_connected()
        a.feed(
            False,
            request(
                "SETUP",
                1,
                extra=(
                    b"Transport: RTP/AVP;unicast;client_port=5678-5679,"
                    b"RTP/AVP/TCP;interleaved=2-3\r\n"
                ),
            ),
        )
        a.feed(
            True,
            response(
                1,
                extra=(b"Transport: RTP/AVP/TCP;interleaved=0-1;source=192.0.2.1\r\n"),
            ),
        )
        a.feed(True, framed(0, rtp(96)))  # Before PLAY; not counted.
        exchange(a, "PLAY", 2)
        a.feed(True, framed(0, rtp(96)))
        a.stop("client_closed")
        setup = a.report["rtsp"]["SETUP"][0]
        self.assertEqual(setup["track"], "unknown")
        self.assertEqual(setup["track_match"], "no_describe_sdp")
        self.assertEqual(setup["requested_transport"], ["udp", "tcp_interleaved"])
        self.assertEqual(setup["selected_transport"], "tcp_interleaved")
        self.assertEqual(
            a.report["post_play_interleaved"],
            {"frames": 1, "verified_video_rtp": 0, "other_or_unclassified": 1},
        )
        self.assertEqual(a.report["outcome"], "play_accepted_video_unobservable")
        for private in ("192.0.2.", "5678-5679", "interleaved=0-1", "RTP/AVP"):
            self.assertNotIn(private, json.dumps(a.report))

    def test_selected_transport_categories_do_not_guess(self):
        for header, expected in (
            (b"RTP/AVP;unicast", "udp"),
            (b"RTP/AVP/UDP;unicast", "udp"),
            (b"RTP/AVP/TCP;unicast", "tcp_without_interleaving"),
            (b"RTP/AVP/TCP;interleaved=0-0", "unknown"),
            (b"RTP/AVP, RTP/AVP/TCP;interleaved=0-1", "unknown"),
            (b"", "unknown"),
        ):
            with self.subTest(header=header):
                a = diag.PlaybackAttempt(1, ALIAS)
                headers = b"Transport: " + header + b"\r\n" if header else b""
                exchange(a, "SETUP", 1, headers=headers)
                self.assertEqual(
                    a.report["rtsp"]["SETUP"][0]["selected_transport"], expected
                )

    def test_partial_response_and_bad_framing_are_not_negative_evidence(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        negotiate(a)
        a.feed(True, b"$\x00\x00\x40")
        a.stop("attempt_deadline")
        self.assertEqual(a.report["observation"], "partial_message_at_stop")
        self.assertEqual(a.report["first_video_packet"], "not_observable")
        a = diag.PlaybackAttempt(2, ALIAS)
        negotiate(a)
        a.feed(True, b"x" * (diag.MAX_HEADER + 1))
        a.stop("attempt_deadline")
        self.assertEqual(a.report["observation"], "framing_or_limit_unobservable")
        self.assertEqual(a.report["first_video_packet"], "not_observable")

    def test_setup_rejected_and_play_missing_response(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        a.tunnel_ready()
        a.proxy_connected()
        exchange(a, "SETUP", 1, 461)
        a.stop("upstream_closed")
        self.assertEqual(a.report["outcome"], "negotiation_not_accepted")
        a = diag.PlaybackAttempt(2, ALIAS)
        a.tunnel_ready()
        a.proxy_connected()
        a.feed(False, request("PLAY", 1))
        a.stop("attempt_deadline")
        self.assertEqual(a.report["outcome"], "negotiation_incomplete")
        self.assertIsNone(a.report["rtsp"]["PLAY"][0]["status"])

    def test_malformed_rtp_not_video(self):
        a = diag.PlaybackAttempt(1, ALIAS)
        negotiate(a)
        a.feed(
            True,
            framed(0, rtp(96, b""))
            + framed(0, b"\x90\x60" + b"\x00" * 10)
            + framed(0, b"\x8f\x60" + b"\x00" * 13),
        )
        a.stop("client_closed")
        self.assertEqual(a.report["outcome"], "play_accepted_no_video")


class PassiveCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_window_scope_budget_and_cleanup(self):
        with (
            patch.object(diag, "MAX_ATTEMPTS", 2),
            patch.object(diag, "WINDOW_SECONDS", 0.03),
        ):
            c = diag.PlaybackCapture()
            result = c.arm("private-key", 6667, ALIAS)
            self.assertEqual(result["build"], "0864-diagnostic-03")
            self.assertIsNone(c.begin("other", 6667))
            self.assertIsNone(c.begin("private-key", 80))
            with self.assertRaises(RuntimeError):
                c.arm("other", 6667, ALIAS)
            one = c.begin("private-key", 6667)
            two = c.begin("private-key", 6667)
            self.assertIsNone(c.begin("private-key", 6667))
            await asyncio.sleep(0.06)
            self.assertIsNone(c.route)
            self.assertIsNone(c.timer)
            self.assertIsNone(one.timer)
            self.assertIsNone(two.timer)
            self.assertEqual(c.snapshot()["omitted_connections"], 1)
            self.assertEqual(c.snapshot()["state"], "window_deadline")
            self.assertNotIn("private-key", json.dumps(c.snapshot()))

    async def test_attempt_deadline_does_not_end_window(self):
        c = diag.PlaybackCapture()
        c.arm("key", 6667, ALIAS)
        try:
            with patch.object(diag, "ATTEMPT_SECONDS", 0.01):
                a = c.begin("key", 6667)
                await asyncio.sleep(0.03)
            self.assertFalse(a.active)
            self.assertEqual(a.report["stop_reason"], "attempt_deadline")
            self.assertIsNotNone(c.begin("key", 6667))
        finally:
            c.finish()

    async def test_existing_relay_forwards_identical_bytes_no_extra_reader(self):
        expected = request("DESCRIBE", 1)
        returned = response(1, 404)
        received = []
        done = asyncio.Event()

        async def server(reader, writer):
            try:
                received.append(await reader.readexactly(len(expected)))
                writer.write(returned)
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                done.set()

        upstream = await asyncio.start_server(server, "127.0.0.1", 0)
        p = pool.OrbwebLanMappingPool(None, {"key": "target"})
        mapping = SimpleNamespace(
            host="127.0.0.1",
            local_port=lambda _: upstream.sockets[0].getsockname()[1],
        )
        p.async_get_mapping = AsyncMock(return_value=mapping)
        async with upstream:
            try:
                p.arm_playback_capture("key", 6667, ALIAS)
                p.async_get_mapping.assert_not_awaited()
                stable = await p.async_get_stable_mapping("key", 6667)
                reader, writer = await asyncio.open_connection(stable.host, stable.port)
                writer.write(expected)
                await writer.drain()
                self.assertEqual(await reader.readexactly(len(returned)), returned)
                writer.close()
                await writer.wait_closed()
                await asyncio.wait_for(done.wait(), 2)
                await p.async_close()
                self.assertEqual(received, [expected])
                p.async_get_mapping.assert_awaited_once_with("key")
                attempt = p.playback_capture.snapshot()["attempts"][0]
                self.assertEqual(attempt["tunnel"]["state"], "ready")
                self.assertEqual(attempt["rtsp"]["DESCRIBE"][0]["status"], 404)
            finally:
                await p.async_close()

    async def test_real_pool_connection_failure_recorded(self):
        p = pool.OrbwebLanMappingPool(None, {"key": "target"})
        p.async_get_mapping = AsyncMock(side_effect=TimeoutError)
        with patch.object(pool, "RTSP_RECONNECT_DELAYS", (0, 0)):
            try:
                p.arm_playback_capture("key", 6667, ALIAS)
                stable = await p.async_get_stable_mapping("key", 6667)
                reader, writer = await asyncio.open_connection(stable.host, stable.port)
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
                writer.close()
                await writer.wait_closed()
                await p.async_close()
                report = p.playback_capture.snapshot()["attempts"][0]
                self.assertEqual(report["outcome"], "tunnel_unavailable")
                self.assertEqual(len(report["tunnel"]["failures"]), 2)
            finally:
                await p.async_close()

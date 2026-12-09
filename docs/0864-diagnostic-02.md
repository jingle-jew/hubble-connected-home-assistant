# Experimental 0864 Diagnostic 02 — Issue #8

**Target:** Oricom OBH650P (0864, firmware 15.60.36).
Based on the exact Diagnostic 01 commit
`6973b1dd4b162a429b86855665fa7ea831ae949d`.

Diagnostic 01 confirmed that some connections returned bytes, but only
actively tested RTSP OPTIONS. Bytes returned by port 6667, including RTSP
replies, do not establish that video arrived. This build observes the normal
live-view connection; it does not try to fix playback or test HTTP controls.

## Test instructions

1. Close all camera views, including dashboards displaying this camera.
   Record the current camera's exact entity ID and the number of Hubble
   devices, including the old empty device. Make a Home Assistant backup and
   save a copy of the installed `custom_components/hubble_connected` folder.
2. Stop Home Assistant Core, replace the complete
   `/config/custom_components/hubble_connected` directory with the folder in
   the ZIP, and start Core. Keep your existing Hubble integration entry.
   Do not remove or re-add the camera or approve Repairs.
3. Before opening live view, go to Developer tools > Actions. As an admin,
   run **Hubble Connected: Observe 0864 live playback**
   (`hubble_connected.diagnose_camera`), select the current Oricom device,
   and perform the action. It returns immediately with a session ID and
   `state: armed`. If the action reports active views, close those views and
   retry after the existing reader disconnects. Do not run another player.
4. Open the camera's live view normally. Give it about 15–25 seconds, note
   whether a first image actually appears, then close the view. Open it again
   normally and note whether the second attempt recovers. Do not also request
   a snapshot or use a second player. The observation ends automatically
   after 120 seconds; each new reader connection is observed for at most
   35 seconds, with up to 48 captured connections. Normal HA/go2rtc retries
   may account for multiple observed connections per open.
5. After the window ends, download the integration diagnostics (Settings >
   Devices & services > Hubble Connected > Download diagnostics). Look for
   `data.diagnostic_0864_playback` with build `0864-diagnostic-02`.
   Export before restarting/reloading: the report is held only in memory.
   Review the export for private information before sharing. Report separately
   whether an actual image appeared on the first and second live-view open.
6. Separately restart HA and compare the exact camera entity ID and device
   count against step 1. Report whether the same ID remains and whether
   a new device appeared. The old empty device may remain; do not remove it.
   This identity check is independent of video playback success.

If the export says there are zero attempts, the expected reader did not
connect during the observation window (or a different route was used).
It is not evidence of a camera-side RTSP failure.

## What the report means

- One attempt is one newly accepted TCP reader on the selected existing
  Orbweb stable listener, not necessarily one UI click. An attempt records
  elapsed milliseconds, a random camera alias, mapping readiness, proxy
  connection, each observed DESCRIBE/SETUP/PLAY request and final response
  status, the last observed stage, stop reason and observation quality.
  A 401 challenge followed by a successful retry is not a final rejection.
- `tunnel.state: ready` evidence is a healthy mapping returned by the existing
  pool (including reuse); `proxy_connected_ms` means the local mapping
  listener accepted a connection, not that the remote RTSP service responded.
- `video_packet_received` means structurally valid RTP on the negotiated
  interleaved RTP channel of a uniquely identified SDP video track and
  advertised video codec/payload type. Audio, RTCP and RTX/FEC are not
  counted. No RTP packet is decoded; a packet is not necessarily a frame,
  a keyframe, or a browser-rendered image.
- `play_accepted_no_video` means PLAY succeeded and no identifiable video
  packet was observed in the bounded, parseable TCP capture. It does not
  establish that video could never arrive. Unknown tracks, unsupported
  framing, UDP/non-interleaved media, truncated messages and observation
  limits produce `not_observable` rather than a false negative.
- `first_image: not_observable` is deliberate: only the tester can confirm
  the displayed image. This observer cannot distinguish go2rtc from HA's
  fallback reader, or browser presentation from decoding.
- `tunnel_unavailable`, `proxy_unavailable`,
  `negotiation_not_accepted`, `negotiation_incomplete` and
  `play_accepted_video_unobservable` identify other observed outcomes.
  Inspect individual methods/statuses and stop reason, not just the outcome.
- An unfinished attempt has `outcome: in_progress`; wait for the window
  deadline before exporting. `omitted_connections` indicates retries that
  exceeded the observation cap.

## Implementation scope and rollback

The integration's camera source, Orbweb port selection, authentication,
reconnection logic, go2rtc registration policy, and HA fallback remain as
in Diagnostic 01. The 0864 is not in the normalized 1844/3667 model set.
Only new connections on the selected unique 0864 Orbweb media route are
observed. A direct LAN or ambiguous route is rejected instead of probed.
The action opens no socket or extra reader; normal HA/go2rtc can still
create their own connections. It cannot attribute them to a specific UI
viewer. No HTTP getters or OPTIONS probes are launched by this action.

The observer forwards bytes unchanged. Temporary parser state is bounded
and discarded on completion/deadline/unload. The report contains only
allowlisted stage names, numeric RTSP status codes, relative times and
anonymous labels; no URLs, CSeq/session headers, credentials, IP addresses,
hardware identifiers, SDP text or media content. Observation timeout
releases the diagnostic state without interrupting the real live view.
One window per integration entry is allowed; a new window replaces the
previous in-memory report.

The build retains the existing identity resolution and legacy ID retention
logic but disables execution of registry migrations and native residual
device removal. No migration is run even if a prior approval is pending.
Existing approvals remain stored; restoring a previous build could process
a previously approved migration. Do not approve migrations before testing.
Normal HA discovery can still register entities/devices, hence the separate
restart check. No camera setting or control port changes are included.

**Rollback:** Export diagnostics first. Stop Core, replace the complete
integration directory with the backed-up Diagnostic 01 folder (not an
overlay), then start Core. Keep the same integration entry. If identity
changes unexpectedly, report the discrepancy before deleting anything.
Restore registry data only from a suitable backup and with explicit approval.

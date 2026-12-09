# Experimental 0864 Diagnostic 01 (issue #8)

This build is intended for the 0864 firmware reports (3.60.64 and
15.60.36 / Oricom OBH650P). It does not assert that either firmware supports
HTTP 8080 or that the video problem has been solved.

## Test instructions

1. Back up the currently installed integration directory, then replace
   `/config/custom_components/hubble_connected` with the complete directory
   from this test build and restart Home Assistant. Keep the existing config
   entry; do not remove or re-add cameras.
2. Enable debug logging from Settings > Devices & services > Hubble Connected.
3. Close camera live views. In Developer tools > Actions, select
   **Hubble Connected: Diagnose an 0864 camera** (`hubble_connected.diagnose_camera`),
   choose the intended 0864 device, and run the action once as an administrator.
   The action has a 90-second overall deadline; incomplete results are labeled.
4. After the action completes, try live view separately on each camera and note
   whether it opens, freezes or recovers. This is necessary to assess actual
   media stability; the action only checks RTSP OPTIONS without starting media.
5. Disable debug logging and download the integration diagnostics before
   reloading or restarting. The report is under `data.diagnostic_0864`.
   Retain the CAM alias, session, build and transport statuses, but review all
   diagnostics and logs for private information before sharing. Do not post
   credentials, registration IDs, MAC/IP addresses, stream URLs or raw payloads.

## Scope

- Only a unique canonical 0864 device from the authenticated owned/subscription
  inventory may be selected. Ambiguous identities are rejected. Manual-only
  registration records are excluded.
- Existing LAN bindings are used only with matching camera MAC and a fresh
  matching complete ARP cache entry before each read; no network scanning.
  An absent ARP cache entry means the LAN diagnostic is skipped.
- Test HTTP ports 80 and 8080 independently on LAN and on existing,
  uniquely identified authenticated Orbweb bindings. A loopback proxy accepting
  a connection is not proof that its remote port is open.
- Seven fixed read-only commands cover temperature, Wi-Fi quality, reported
  video bitrate, brightness, contrast, night vision and image flip.
  The report distinguishes HTTP status, transport failure and parsed getter
  evidence. No redirects, arbitrary commands, raw payloads or setters.
- Cloud detail and three known read-only job getters are tested using the
  existing authenticated session. These jobs use the existing publish-and-poll
  API; they are not configuration changes. The operation count counts logical
  attempts, not individual tunnel frames or cloud job polling requests.
- RTSP OPTIONS uses the existing route or the known direct RTSP endpoint.
  An OPTIONS response does not establish successful playback, nor confirm
  every RTSP method. Live-view testing and correlated existing stream logs
  remain required.
- No default transport or port changes, no new camera entities or automatic
  capability-based control enablement. An active diagnostic can compete with
  normal video/telemetry for the camera tunnel. Close live views first.
- One run per entry, at least 60 seconds between starts, at most 34 logical
  operations, 16 KiB per HTTP response, bounded per-operation timeouts and
  overall deadline. Reports are held in memory (up to 16 per entry) and cleared
  on reload. Unloading cancels the active run.
- Revert by restoring the backed-up integration folder and restarting HA.

The results are experimental. A port accepting TCP or HTTP is not proof of a
compatible Hubble command service. A successful read is not proof of write
support. Timeout or missing data is not proof of unsupported capability.

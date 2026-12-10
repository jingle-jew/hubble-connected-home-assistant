# Experimental 0864 Diagnostic 03 (issue #8)

For the Oricom OBH650P (0864, firmware 15.60.36), based on Diagnostic 02
(`77422ca`). On that build some RTSP attempts reached PLAY 200 without
displaying an image. Diagnostic 03 observes transport per SETUP even if
the SDP media track was not matched.

## Test

1. Close camera views and back up the installed
   `custom_components/hubble_connected` folder. Replace the complete
   folder with the one from this build and restart Home Assistant.
   Keep the existing integration entry and registry.
2. In Developer tools > Actions, select `hubble_connected.diagnose_camera`
   (Observe 0864 live playback) and choose the Oricom device.
3. Open live view for 15–25 seconds, close it and reopen it once. Note
   whether an actual image appeared on either try. Do not start a second
   player or request a snapshot during the test.
4. After the 120-second window ends, export the integration diagnostics
   before restarting or reloading. Review and share
   `data.diagnostic_0864_playback` with build `0864-diagnostic-03`,
   along with the first/second image result. Raw logs are not needed.
5. To roll back, restore the complete backed-up integration folder and
   restart Home Assistant without removing the integration.

## Read the report

- Each SETUP separately records `requested_transport` (categories offered)
  and `selected_transport` (category from a successful response: UDP, TCP
  interleaved, TCP without explicit interleaving, or unknown/ambiguous).
  A missing or unsuccessful reply leaves the selection null. The category
  alone does not establish whether the SETUP was for video.
- `track_match` distinguishes a matched control URI from missing SDP,
  unusable controls, an unmatched URI, and ambiguous controls. Track
  matching remains deliberately conservative.
- `post_play_interleaved` counts observed complete interleaved frames on
  the same TCP connection after a successful PLAY response. Verified
  video RTP is distinct from other/unclassified frames. A truncated or
  unparseable capture cannot rule out media, and another transport is
  outside this observer. None of these counters proves an image was rendered.

The observer never opens a second connection, changes the chosen transport,
modifies camera settings, or changes identity resolution or registry behavior
from Diagnostic 02. The report contains no raw transport headers, addresses,
ports, SDP, stream URLs, or media.

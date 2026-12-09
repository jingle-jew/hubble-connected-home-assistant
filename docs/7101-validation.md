# HubbleClub 7101 validation build (issue #6)

Experimental build: `7101-validation-01`, for model 7101 (device model ID
15101), firmware 03.60.32. It descends from the previously tested commit
`0525f111bea33e6c960a6f18f5022693d5143b09` and includes the generic identity and
Orbweb stability fixes.

## Tester instructions

1. Back up your installed `/config/custom_components/hubble_connected` folder
   outside `custom_components`. Unzip the supplied archive and replace the entire
   installed folder with its `custom_components/hubble_connected` folder. Keep
   your existing integration entry. Restart Home Assistant.
2. Close all live views of the camera, including the app and HA dashboards. Wait
   for any remaining HA stream connection to close.
3. Open **Developer tools > Actions**. Select **Hubble Connected: Validate my
   camera** (`hubble_connected.validate_camera`), then select your 7101 device.
   Leave **Test writes** off for a read-only test. If you explicitly agree to
   temporary brightness, night-vision and image-flip changes, enable **Test
   writes** and confirm **Live video is closed**. Do not open live video while
   the test is running. No bitrate changes are made.
4. Run the action once and copy the returned report. It may take several minutes
   if commands time out. Alternatively, download the integration diagnostics
   before restarting or reloading HA and copy only the `data.validation_7101`
   section. This is the latest report for that integration entry.
5. If any restoration is **unconfirmed**, do not repeat the write test. Check
   the indicated setting in the Hubble app and restore the original value shown
   in the report. If you cannot interpret the raw code, compare the image and
   the app's original setting rather than guessing.
6. Open live video, verify that it starts and remains stable, close it, and reopen
   it. Send back the reviewed validation report and tell us whether video opened,
   stayed stable and reopened successfully. Please do not send raw debug logs,
   account details, camera IDs, network addresses, credentials or stream URLs.

## Reading the report

- `read: fresh`: a new getter returned a valid value, not just an HTTP success.
- `read: cached`: the new read failed but an unexpired sensor value exists;
  the reason identifies the fresh-read failure.
- `read: failed`: the new read failed and no usable cached value exists.
- `read: not_tested`: no suitable route or the validation was cancelled.
- `entity: matches`: the current HA state matches the reported numeric value
  (temperature is compared in HA's configured unit).
- `entity: mismatch`, `present_unverified`, `absent`, or `unavailable`:
  the entity could not be shown to match, has no reported value to compare,
  is not registered, or has no usable current state, respectively.
- Each optional write reports the original value, attempted alternative,
  observed value, and restoration result when available. A setter
  acknowledgement is not proof that the setting changed. An ignored write
  is a failed test even when the original value is confirmed restored.

Temperature and bitrate use the existing cloud getter job API; the three image
settings use the authenticated, media-idle Orbweb HTTP client. Existing 3667
setter names and bounded ranges are used experimentally on the 7101, whose
getters have been confirmed on this firmware. The 7101 setters themselves have
not been confirmed on hardware. Unknown or out-of-range originals are never
written. Each attempted write is followed by a restoration attempt and a fresh
getter. If restoration cannot be confirmed, remaining writes are skipped and
the affected sensor's cached value is invalidated.

The diagnostic does not create any entities, write bitrate, change stream
configuration, or run automatically. The existing sensor polling remains
enabled; it pauses while a manual validation runs to avoid interleaved commands.
Active HA video has priority over the diagnostic. HA cannot detect every
external viewer, so the operator must close all live views before writes.
If a stream opens or the device loses connectivity mid-test, restoration may
not be possible; check the app as instructed. A forced HA shutdown can also
interrupt restoration. This is a test build, not a hardware support guarantee.

## Rollback

Close the test and all live views. If restoration was unconfirmed, check the
setting in the Hubble app first. Replace the complete experimental integration
folder with the backup from step 1 and restart HA. Keep the same integration
entry; there is no new validation-specific persistent state to remove. This
build includes the already-existing identity fixes, so back up HA configuration
and registry data as well if you are reverting across those fixes. Do not
restore registry data from a backup unless needed and understood.

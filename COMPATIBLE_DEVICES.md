# Compatible devices

Find your camera's setup method, video path, sensors and controls in the
[devices and features guide](https://github.com/jingle-jew/hubble-connected-home-assistant/wiki/Devices-and-features).
It covers the tested 0667, 1667 (MBP167), Luvion Essential Connect 1844,
3667 and Motorola VM85CONNECT. Check the model and firmware when comparing results.

## New controls and existing installations

New read-only entities require a valid, current response from the camera on
their own transport. A later successful read can add the entity without a
restart. Inventory data, empty responses, and temporary errors are not proof.

New controls require evidence of a successful write for the exact model,
transport, firmware and setting. The historical 1667 and 3667 control reports
in this repository do not identify the tested firmware precisely enough to
establish such a profile. Consequently, new installations do not automatically
add controls until a complete profile is documented. Reads alone do not prove
write support, and setup does not try writes.

Previously registered controls remain eligible, including disabled ones. The
integration retains their registered device associations. If the existing
association cannot be resolved safely, it leaves the registry entry untouched
rather than assigning it to another device.

## HubbleClub 7101

GodofGTASA tested firmware `03.60.32` with the registration ID field blank.
Home Assistant discovered the camera through the Hubble account's subscription
list and played live video over Orbweb on the same LAN. **Live video is
confirmed; sensors and controls are not yet verified.** Local sensor and
control entities were unavailable in the reported setup, and the cloud
inventory returned no temperature or Wi-Fi strength.

[Hardware report](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/4#issuecomment-7111737685) · [Sensor and control testing (#6)](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6)

## Model 0864 (experimental)

On firmware `3.60.64`, a development build discovered both cameras on the
tester's Hubble account. Only one camera played live video in the reported
test after restarting Home Assistant. The follow-up build has not yet been
verified on both cameras. Sensors and controls are unverified. **This model
is not listed as supported in a published release.**

[0864 testing (#8)](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/8)

## Motorola credential helper coverage

The [Python credential helper](tools/extract_vm85_credentials.py) targets the
Motorola Nursery Android app's VM85CONNECT diagnostic format. It runs with
Python 3.10+ and ADB without third-party Python packages. Synthetic extraction
and ADB workflow tests run on Linux; physical phone/camera validation and
execution on macOS and Windows remain outstanding. The existing Windows
PowerShell helper is retained unchanged. These helper checks do not add new
hardware to the tested camera table above.

VM65X Connect is **not verified** for this helper or the VM85 manual profile.
[Issue #3](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/3)
reports email-OTP login in another app (`com.hubble.care`), not a successful
Motorola Nursery credential capture. Hardware, firmware, app, and log-format
compatibility must be established separately from cloud login support.

[Installation, privacy, and troubleshooting](docs/vm85-credentials.md#install-python-and-adb)

## Report a model

For a new model or firmware, describe which features worked on the physical
camera and include reviewed diagnostics if available.
[Diagnostics guide](https://github.com/jingle-jew/hubble-connected-home-assistant/wiki/Troubleshooting-and-diagnostics) · [Report a model](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/new/choose)

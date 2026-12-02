# Discover camera capabilities

The experimental Home Assistant action checks what one Hubble account camera reports through each available connection. On a HubbleClub 7101, for example, a working picture, a temperature in the account inventory and a temperature read from the camera are three separate observations. The action records the evidence for each. A run creates no entities and sends no setting changes.

## Run it from Home Assistant

1. Use an administrator account. Keep the existing Hubble Connected entry. In **Settings → Devices & services → Hubble Connected**, open the integration menu and choose **Enable debug logging**.
2. In **Developer tools → Actions**, select **Hubble Connected: Discover capabilities** (`hubble_connected.discover_capabilities`). Select one camera. Leave **Transports** unspecified for the first run. The camera must belong to a loaded entry and appear in its authenticated owned or subscription inventory.
3. Choose **Perform action** and allow up to 90 seconds. The response gives the anonymous camera alias, session, routes tested and conclusions. A camera already streaming can still supply cloud information. To include its Orbweb command path, run the action when nobody is watching its live view. If a viewer starts during an Orbweb read, video takes priority.
4. Go back to the Hubble Connected integration menu and choose **Disable debug logging** to download the log. Use the **entry's menu → Download diagnostics** to obtain the JSON. The report is under `data.capability_discovery`. Download it before reloading the entry or restarting HA. Another run on the same camera replaces its previous report.
5. Review the files locally. Share the selected report and the relevant lines containing `Capability probe` and its session label. The HA download wrapper, other integrations’ logs and the download filename can contain installation details. You can share just the report object with a neutral filename. Sharing is manual.

To repeat only a particular check, select one or more transport names in the action. The initial 7101 investigation needs no registration ID, password entry, shell, Android device or media upload.

## What the probe can ask

| Transport | Request or observation | Meaning |
| --- | --- | --- |
| `cloud_inventory` | GET `/v6/devices/own.json`, GET `/v2/devices/subscriptions`, GET `/v6/devices/{camera}.json` | Looks for the selected camera in each response and samples its settings, status, environment, hardware structure and capability declarations. Only the selected record enters the report. |
| `orbweb_lan_http` | HTTP GET on port 80 inside the authenticated Orbweb LAN mapping | Reuses the existing rendezvous, camera authentication and port pool. A diagnostic request opens one command channel. It yields to a viewer and does not use the RTSP proxy’s close-and-retry policy. |
| `lan_http` | HTTP GET on the selected camera's direct port 80 | Checks that the current ARP cache still matches the MAC from the account to the selected IP. A missing or conflicting association skips this route. There is no neighbor probing. |
| `cloud_jobs` | POST `/v1/devices/{camera}/publish_command.json`, then GET `/v1/jobs/{job}` | Submits one of three fixed read requests. Each poll counts separately. An accepted job can still time out or return an unusable device result. |

Hubble Connected and HubbleClub use the runtime's accepted cloud profile. HubbleClub for Partners can use the partner profile on the same API. The action does not switch tenants or open another login session. It records the configured video route as context. It never requests a snapshot, opens RTSP media, or starts NAT, shunt or relay discovery. Manual-only Motorola and unassociated LAN devices do not qualify for this build.

Both HTTP paths use `/?action=command&command={getter}`. The following groups describe the candidate registry.

| Reads | Direct LAN | Orbweb LAN | Cloud job |
| --- | --- | --- | --- |
| `value_temperature`, `get_wifi_strength`, `get_video_bitrate` | Yes | Yes | Their uppercase command names |
| `get_brightness`, `get_contrast`, `get_night_vision`, `value_flipup` | Yes | Yes | — |
| `get_wifi_connection_state`, `get_blink_led`, `get_version`, `get_default_version`, `get_model`, `get_soc_version`, `get_resolution`, `get_spk_volume`, `get_motion_area` | Yes | — | — |

Temperature, Wi-Fi quality and bitrate take priority across the transports. Wi-Fi quality from the getter is a percentage. A separate RSSI field, when available, uses dBm. The motion-area getter describes a configuration, not a motion event. Pan, tilt, zoom, saturation, ambient light, microphone, sound, humidity and other features can surface as metadata. Adding a getter requires independent evidence for its read semantics.

## Read the report

Start with the build, firmware, selected transports, tested transports and session outcome. Find a capability in `capabilities`, then match its `evidence` to an `observations[].id`. The observation identifies the route, endpoint template, command, elapsed time and individual requests. Cloud exchanges can contain both an HTTP status and an application or job status. Capability records distinguish an inventory value from a fresh device getter by their source and evidence. A fresh inventory request can still return a cached vendor value. The separate CACHE observation records what survived normalization at integration setup, even if a later cloud request fails. Its readings are marked unverified.

| Status | Interpretation |
| --- | --- |
| `advertised` | A setting or capability declaration exists. Listed values, bounds and modes describe the vendor metadata. |
| `endpoint_responding` | A service responded. Consult its status and the individual readings before drawing a hardware conclusion. |
| `confirmed_readable` | The identified operation returned a value of the expected form within the accepted domain. |
| `no_data` | No usable data was supplied, including empty content or HTTP 204. Inventory evidence distinguishes missing, null and empty fields. |
| `unsupported` | The device explicitly rejected this command as unsupported. This conclusion applies to the recorded operation and route. |
| `authentication_error`, `permission_error` | Credentials or permissions prevented a check. |
| `protocol_error`, `invalid_response` | The connection or framing could not be interpreted, or the payload did not match the expected getter or value. |
| `transport_error`, `timeout`, `rate_limited` | Connection failure, expired time budget or throttling. |
| `unverified`, `not_tested` | Evidence is insufficient or the operation was skipped. Inspect the reason, including unavailable route, media in use, uncertain identity or exhausted budget. |
| `confirmed_writable` | Reserved for separate active validation. The read-only build always leaves this list empty. |

`comparisons` links readable observations of the same capability. A difference may reflect measurement time, caching or scale. A single matching value establishes agreement for that session. For the 7101, compare a returned temperature with the parent unit and note its unit and approximate time. Compare a night-vision reading with the observed scene or parent-unit indication. No change to the camera is necessary.

A settings list shared by several model reports is evidence for a possible vendor-wide schema. A declaration alongside a successful device getter is stronger evidence for that model and firmware. A single report cannot determine how all Hubble cameras implement that schema.

## Architecture and privacy

The HA action resolves the selected registry device to exactly one account-listed camera. A lock shared by the action across config entries prevents two runs on the same camera registration. The entry stores only the latest sanitized report per camera in memory. Reloading an entry cancels its outstanding discovery. Normal startup and polling never invoke the action.

The plan admits up to 32 application requests, with sequential operations spaced by at least 150 ms and a 90-second session deadline. Cloud job polls use the cloud client's poll interval. The underlying authenticated Orbweb setup has its own protocol exchanges. Missing prerequisites, errors, or limits can leave some planned operations untested. Cloud responses are capped at 1 MiB after decompression and command responses at 64 KiB.

The report uses a random camera alias and a separate random run label. Recognizable combinations of reviewed technical words can appear in an unfamiliar key. Other field names outside the reviewed vocabulary receive consistent aliases within that report. Only validated numbers, approved enumerations and constrained firmware or model labels are exported. The schema samples bounded depth, object sizes and arrays. It can retain a vendor reference as an anonymized path template. The probe never follows that reference. Raw bodies, exception text, identifiers, authentication material, media and full URLs are excluded. A new unknown field may therefore require a reviewed schema addition before its precise meaning can be established.

## Extend the probe

- `probe_action.py` resolves the HA device and eligible routes. Keep account identity and current LAN association checks here.
- `probe_registry.py` lists read-only candidates, source-specific availability and value validators. Record the source of each proposed getter, the models that supplied the evidence, expected type, unit and accepted forms. Numeric read bounds are parsing limits, not evidence for a writable range.
- `capability_probe.py` schedules requests and records evidence. It calls the existing HTTP, cloud-job and Orbweb clients. Add a new transport only when the integration already has a legitimate authenticated route and the read can coexist with normal use.
- `probe_report.py` projects selected cloud records into safe schemas, measurements and settings. Expand the reviewed field vocabulary or reference templates only with privacy fixtures for nested keys and values.
- Add synthetic tests for valid, empty, malformed and secret-bearing responses, and for the exact read requests sent. Validate model-specific conclusions on owner-operated hardware before changing entity creation, polling or compatibility tables.

A future write test would require its own action, explicit consent, a known reversible command, an initial-state read, readback after the change and verified restoration. This build implements only the read-only registry and action.

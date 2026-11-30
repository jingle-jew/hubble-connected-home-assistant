# Clean-room protocol notes

This document describes the interoperability boundary implemented by the
integration. It intentionally omits account data, device identifiers, network
addresses, captured payloads, and proprietary application code.

For a guided explanation with network diagrams, read
[Connections and protocols](https://github.com/jingle-jew/hubble-connected-home-assistant/wiki/Connections-and-protocols).

## Evidence policy

Protocol behavior is classified as one of:

- **observed**: visible in network traffic produced by an owned device and an
  authorized account;
- **corroborated**: independently reproduced by the clean-room implementation;
- **hypothesis**: not used by the runtime until verified.

Tests contain only synthetic identities, locally administered MAC addresses,
documentation-only IP addresses, and in-memory byte streams. The repository
does not distribute vendor applications, Java archives, decompiled source, or
packet captures.

## Authentication and ownership boundary

For cloud-provisioned Orbweb cameras, the integration takes these steps:

1. authenticate the user's account against the Hubble API;
2. request the owned-device and subscription inventories and resolve eligible
   subscription cameras by registration ID;
3. obtain the selected camera's Orbweb session identifier and password;
4. request Orbweb rendezvous candidates;
5. negotiate encrypted tunnel key material;
6. authenticate the mapped camera control service with the per-camera password;
7. carry RTSP and verified camera reads and controls after those steps succeed.

Incorrect account credentials, mismatched identities, malformed responses, and
camera authentication failures are rejected. Generated client identifiers are
installation-scoped protocol values, not substitutes for account or camera
credentials.

## Network map

| Boundary | Purpose | Runtime status |
| --- | --- | --- |
| `api.hubble.in` over HTTPS | account authentication and owned-device inventory | enabled |
| `rdz.orbwebsys.com` over HTTPS | Orbweb rendezvous discovery | enabled |
| returned rendezvous host over TCP | client registration and direct-session signaling | enabled |
| camera high TCP port | encrypted same-LAN Orbweb tunnel | enabled |
| camera ports 9001 and 6667 inside the tunnel | camera authentication and RTSP | enabled |
| camera port 80 inside the tunnel | verified 3667 HTTP readings and bounded controls | enabled |
| NAT/shunt/relay services | off-LAN fallback | parsed and tested in isolation, disabled at runtime |

Hubble also documents RTMP, HTTP command/file transfer, STUN, and high UDP P2P
ports for portions of its product family. Their presence does not imply that a
specific model exposes RTSP or uses every transport.

## Media boundary

The verified camera-side media service produces RTSP carrying H.264 video and,
on tested models, G.711 A-law audio. Model and firmware behavior varies. The
integration therefore probes the actual endpoint and does not assume port 554
or ONVIF support.

Orbweb tunnel lifetimes can be shorter than a Home Assistant player session.
The integration exposes a stable loopback RTSP port per camera and replaces the
encrypted transport behind it. Consumers reconnect to the same local URL rather
than retaining an expired dynamic mapping.

Each mapped TCP channel delivers camera data through its own bounded queue.
If a local client disconnects or stops reading, Orbweb closes that request with
the native disconnect handshake and continues serving the other channels. Late
data for a recently closed request still has to match its route and sequence.
A remote transport error or invalid tunnel frame invalidates the mapping.

The pool serializes authenticated tunnel setup per camera. The RTSP proxy tries
again after transient connection failures with bounded backoff and shares a
cooldown across concurrent opens for that camera. Home Assistant retries its
existing stream source while the stable listener is alive. The integration only
updates that source when the listener or its downstream RTSP endpoint changes.

## Collecting Orbweb diagnostics

1. Open **Settings → Devices & services → Hubble Connected**. From the
   integration entry's menu, select **Enable debug logging**.
2. Reload the integration to record discovery and backend selection. Open the
   affected streams individually and then together. Note when each stream
   starts, stalls, or resumes, and which camera it was.
3. Select **Disable debug logging** to download the log, then select
   **Download diagnostics** from the same menu. Share reviewed excerpts from
   the `custom_components.hubble_connected` loggers and the reviewed diagnostics.

The same runtime camera alias appears in discovery, capability, stream and
tunnel messages. It renews when the integration reloads. The tunnel identifier
changes for each connection attempt and the request number identifies a TCP
channel within that tunnel. Camera capability observations describe getter
results. A valid response establishes support for that read. A transport
failure marks a getter temporarily unavailable, an inconclusive response is
unknown, and an unsupported result requires existing model-specific evidence.
Local control entities become available when their own getter responds.

Keep credentials, account and device IDs, addresses, and RTSP URLs out of
reports. Home Assistant's own stream loggers and historic
`hubble_cloud_structure.json` files can contain device or network details.

## 3667 readings and controls

The verified 3667 maps its HTTP command service only inside the authenticated
Orbweb tunnel. The integration sends `value_temperature`, `get_wifi_strength`,
`get_video_bitrate` and verified image and mode requests to camera port 80.
It validates the HTTP status, response prefix, type, range, encoding, and
maximum response size. These reads share the
same renewable Orbweb mapping as RTSP and do not call the Hubble
`publish_command` job API. The local command client also checks acknowledgements
for brightness, night vision, bitrate and ceiling-mount changes. A 3667 without the Orbweb command
binding may use cloud jobs for temperature, Wi-Fi strength and bitrate.
The 0667 and 1667 retain their direct LAN HTTP path.

## Defensive implementation rules

- All binary lengths, field widths, roles, ports, identities, and operation
  sequences are bounded and validated.
- Secret fields are excluded from representations, logs, diagnostics, and test
  fixtures.
- Packet decoders report structure only; they never print application bodies.
- Normal setup does not run the experimental NAT, shunt, or relay paths.
- Local discovery reads the existing ARP table and verifies candidates; it does
  not sweep the subnet.
- State-changing camera commands are exposed only when their exact value ranges
  were verified and are initiated explicitly by the Home Assistant user.

## Compatibility expectations

The cloud API and Orbweb protocol are undocumented vendor interfaces and may
change. A failure should be classified at the cloud, rendezvous, tunnel,
authentication, RTSP, or media boundary without logging the associated secret.
Compatibility reports must use Home Assistant diagnostics and must never
include raw captures or config-entry storage.

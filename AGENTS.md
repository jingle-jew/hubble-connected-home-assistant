# AGENTS.md

Instructions for AI-assisted contributions to Hubble Connected for Home Assistant.
Apply these rules from the repository root. Read any more specific instructions
in the directories you change. Follow [CONTRIBUTING.md](CONTRIBUTING.md) and
[SECURITY.md](SECURITY.md); this file does not grant access to accounts or devices.

## 1. Start with the evidence

- Read the relevant issue, [compatibility notes](COMPATIBLE_DEVICES.md),
  [protocol notes](docs/protocol.md), implementation and nearby tests.
  Confirm the branch or commit being discussed. A test build is not `main`.
- Identify the retail model, model code, firmware, Home Assistant version,
  transport and exact symptom when known. If identifiers disagree, stop and
  resolve the mismatch before changing model-specific behavior.
- For inspection-only requests, report findings without modifying anything.
  For a requested fix or feature, explain the relevant path, make the smallest
  useful change, and add targeted coverage. Don't refactor unrelated code.
- Keep **reported**, **reproduced with synthetic tests**, **verified on hardware**,
  and **available in a published release** separate. Mark hypotheses as such.

## 2. Find the right layer

| Area | Start here |
| --- | --- |
| HA setup, entity registration and lifecycle | `custom_components/hubble_connected/__init__.py`, `config_flow.py`, `coordinator.py`, entity platforms |
| Cloud authentication, inventory and jobs | `custom_components/hubble_connected/cloud.py`, `discovery.py` |
| Direct LAN commands | `custom_components/hubble_connected/local.py` |
| Authenticated Orbweb transport and commands | `custom_components/hubble_connected/orbweb/` |
| Video routing and recovery | `custom_components/hubble_connected/camera.py`, `stream_bindings.py`, `restream.py` |
| Diagnostics, fixtures and regression tests | `custom_components/hubble_connected/diagnostics.py`, `tests/`, `docs/protocol.md` |

Treat cloud inventory, cloud jobs, direct LAN HTTP, tunneled commands, and video
as different paths. Do not introduce fallback between them without model-specific
evidence. Preserve subscription-only discovery, blank optional registration IDs
where supported, stable entity IDs and per-camera bindings. Do not identify two
cameras as the same device just because they share a name or model.

## 3. Add features without guessing

- An inventory field, a successful read, and a working control are three
  different things. A working video stream does not prove command support.
  Verify the model, firmware, route, units and value meanings before adding
  compatibility claims. Do not copy another model's ranges or mode mappings.
- Use read-only entities for verified reads. Preserve valid zeroes. Keep
  absent, invalid, stale and explicitly unsupported responses distinct where
  the protocol allows. A single read failure must not take the camera offline.
- A getter does not establish a matching setter. An acknowledgment does not
  establish that the state changed. Never guess a command or expose arbitrary
  commands. A proposed write must have a documented command, value range and
  model scope before it becomes a normal control.
- Treat hardware write validation as a separate, explicit owner-approved test:
  one setting on one authorized device, with a readable baseline, a known-safe
  change, readback and verified restoration. No writes in read-only probes,
  normal startup, polling or automated discovery. If restoration fails, report
  it clearly and stop further writes.
- Prefer small, bounded, cancellable reads. Preserve live-video priority; defer
  competing diagnostics or polling rather than interrupting playback. Bound
  response sizes, timeouts and retries, and release resources on unload.
  Add regression coverage for shared transport or stream changes, including
  reconnect and two-camera isolation when relevant.

## 4. Clean-room and privacy boundaries

- Use only authorized accounts and owned or explicitly authorized hardware.
  Ask first before running live cloud/device tests, changing settings, or
  deploying experimental code to a real Home Assistant instance.
- Do not use or distribute proprietary APKs, libraries, firmware, decompiled
  source, raw captures or packet payloads. Don't bypass authentication or
  open runtime relay/off-LAN paths as an incidental change.
- Do not put secrets, real email addresses, camera/account IDs, MACs, hosts,
  network addresses or stream URLs into AI prompts, fixtures, logs, issues,
  or commits. Use redacted shapes and synthetic fixtures (see CONTRIBUTING).
  Diagnostics must be safe by default; include structure and failure category
  rather than dumping vendor responses. Use [SECURITY.md](SECURITY.md) for
  reporting sensitive findings privately.

## 5. Verify and report

Run the applicable targeted tests first, then mirror
[CI](.github/workflows/validate.yml) before proposing a PR. The Python job
currently uses Python 3.13 with `cryptography` and `ruff`:

```sh
ruff check custom_components tests tools
ruff format --check custom_components tests tools
python -m unittest discover -s tests -v
```

- If changing HA setup, services, or entities, exercise registration and
  unload with a compatible Home Assistant runtime installed. The standard
  Python CI job does not install Home Assistant. A skipped HA test or missing
  hardware check is not a pass. Check Hassfest/HACS status when applicable.
- Cover the change with a positive case and the most relevant failure path.
  For protocol or transport changes, use synthetic cases such as empty,
  malformed or delayed replies, disconnects and cancellation. No live devices
  or secrets should be required for the standard test suite.
- Summarize what changed, what commands ran, pass/skip/fail results, and what
  still needs hardware validation. Record the model, firmware and route for
  any confirmed hardware result. Update compatibility docs only to the level
  supported by the evidence.

## 6. Branches, test builds and public actions

- Preserve other people's changes and unrelated working-tree files. Keep
  patches focused. Use a topic branch for changes; include the issue number
  when applicable. Do not force-push, merge to `main`, tag, bump the release
  version, or publish a release unless explicitly asked.
- If asked for a tester build, prefer a GitHub source ZIP pinned to the exact
  commit SHA. Verify that it contains `custom_components/hubble_connected`.
  Provide install and rollback steps, what to test, and what redacted results
  to return. A test ZIP does not require a release or prerelease.
- Leave GitHub comments or PR descriptions as drafts unless asked to post or
  open them. Don't contact a tester or request credentials on the maintainer's
  behalf without approval.

## 7. Case study: from hardware evidence to a PR (issue #6)

[Issue #6](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6)
covers a HubbleClub 7101 on firmware `03.60.32`. The
[probe report](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6#issuecomment-7387386852)
records two cloud readings (temperature and video bitrate) and three Orbweb LAN
readings (brightness, night vision, and image inversion). Those observations
led to a [pinned read-only test build](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6#issuecomment-7393015281).
The probe report verifies the readings on that unit; it does not verify entity
behavior in the follow-up build or any write command.

The workflow separates three kinds of work:

- **Hardware validation:** The device owner runs the documented checks and
  keeps control of the camera and Home Assistant instance. Useful evidence
  includes the build SHA, firmware, HA version, a temperature comparison with
  the parent monitor, the reported values, and whether live video still works.
  The AI receives only redacted observations, with no account or device access.
- **Reproduction and patch:** The AI checks both `main` and the pinned branch
  for an existing fix. As an illustrative failure, if a valid zero were shown
  as unavailable, a synthetic fixture could reproduce the bug before a
  targeted parser or entity change. The zero-value case is hypothetical, not
  a finding from the hardware report.
- **Review and submission:** A verified code gap can produce a topic branch
  in a fork and a proposed PR against the maintainer's intended base. The PR
  reports the checks run and links to #6 without closing it for a partial fix.
  Posting requires contributor approval. If no code gap is found, a short
  hardware report in the issue is sufficient.

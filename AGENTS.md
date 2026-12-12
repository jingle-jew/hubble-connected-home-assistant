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

## 7. Release preparation

- Use `.github/release-notes-template.md` for every stable release and pre-release.
- Write release notes in English. Focus on user-facing benefits and actual changes.
- Compare the previous published tag with the intended release commit. Include direct
  commits as well as merged pull requests; GitHub's generated notes are only a
  supplementary source.
- Keep `CHANGELOG.md` up to date. Record pending changes under Unreleased and move
  them into a dated version section when preparing the corresponding release.
- Keep the release tag and integration version in
  `custom_components/hubble_connected/manifest.json` consistent.
- State the actual declared minimum Home Assistant version only when it can be
  verified. Distinguish minimum compatibility from the version used in testing.
- Never claim support for untested hardware or unverified commands. Distinguish
  model discovery, video, telemetry, and control support. Identify experimental
  features and known limitations.
- Report real test results and skipped tests. Confirm Hassfest and HACS results
  for the release candidate; do not report pending checks as passed.
- For pre-releases, include a visible pre-release warning and mark the GitHub
  release as a pre-release. Keep unrelated experimental branches out of stable
  release scope unless explicitly approved.
- Document migration behavior, breaking changes, upgrade precautions, and
  rollback limitations when relevant. Do not promise preservation of registry
  data beyond what the implementation and tests establish.
- Omit empty optional sections and remove all template placeholders before
  publishing. Credit actual contributors and link relevant issues or pull requests.
- Do not expose credentials, identifiers, private network details, or stream URLs.
- Do not create or push a release tag, publish a release, or deploy an integration
  without the maintainer's explicit approval.

GitHub's `.github/release.yml` categorizes generated PR notes by label. The Markdown
template is the canonical structure for the curated release body; GitHub does not
automatically load that Markdown file into the release editor.

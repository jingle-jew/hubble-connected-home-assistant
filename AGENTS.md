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

## 7. Worked example: test a 7101 and propose a PR (issue #6)

[Issue #6](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6)
follows a HubbleClub 7101 on firmware `03.60.32`. The contributor owns the
camera. Their AI assistant can help interpret results and prepare code without
having access to the camera, the account, or the Home Assistant instance.

1. **Use the official issue instructions.** Read the
   [original probe report](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6#issuecomment-7387386852)
   and the
   [follow-up test build instructions](https://github.com/jingle-jew/hubble-connected-home-assistant/issues/6#issuecomment-7393015281).
   Check the exact build SHA. The contributor reviews the change, backs up the
   integration, and installs the pinned build themselves. Keep the existing
   entry; use the documented rollback if anything stops working.
2. **Collect evidence from the integration, not by scanning the camera.**
   Compare the temperature to the parent monitor at roughly the same time.
   Record the cloud-reported bitrate and the three Orbweb readings (brightness,
   night vision, and image inversion) when available. Close the live view for
   Orbweb readings and reopen it afterward to check the stream. Record what
   worked, what did not, and whether video remained stable. Do not change
   settings as part of this test. Give the AI a small, redacted excerpt and the
   relevant values, not a full unreviewed diagnostic export.
3. **Propose a patch only for a gap the evidence supports.** Check `main` and
   the posted test branch so you don't duplicate an existing fix. For example,
   if a tested getter returns a valid zero and the integration drops it, first
   reproduce that behavior with a synthetic fixture. If reproducible, patch
   only the relevant parsing or entity code and run the applicable tests. If
   everything works, a short issue report is more useful than a redundant PR.
4. **Use a fork and review the diff.** Prepare the patch on a topic branch of
   your fork against the maintainer's intended base. If the code being fixed
   only exists in the test branch, ask where the maintainer wants the patch
   before opening a PR. Keep the PR in draft until you review the proposed
   changes, test results and redacted evidence. Use `Refs #6` for a partial
   fix; don't close the issue unless the full scope is resolved.

Copyable prompt for the contributor:

```text
I own the HubbleClub 7101 described in issue #6. Read this repository's
AGENTS.md and the maintainer's test instructions. Help me validate the pinned
read-only build. I will run the checks on my camera and give you the exact
SHA, firmware, HA version and a redacted result. Do not connect to my account
or device, run additional probes, or change settings.

Separate what I observed on the camera from what the code and synthetic tests
show. Check main and the test branch for an existing fix. If there is a
reproducible gap, prepare the smallest patch and a synthetic regression test
on a topic branch in my fork. Report what ran and what remains unverified.
Draft a PR description referencing #6, but don't push, open a PR, or post on
GitHub until I approve. If there is no patch to make, draft a short issue
report instead.
```

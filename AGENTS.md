# Repository instructions

## Release preparation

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

# comfort_HA (Jack's fork of the Mitsubishi Kumo Cloud integration)

Releases come from this fork, `smack000/comfort_HA`; never from upstream `jjustinwilson/comfort_HA`.
Austin installs them through the Home Assistant Marketplace, which only sees published releases.

## Releasing a version

1. Bump all three in the same commit: `version` in `custom_components/kumo_cloud/manifest.json`,
   `LOG_VERSION` in `custom_components/kumo_cloud/const.py` (it sets the `[vN]` log tag), and a
   `## [X.Y.Z] - YYYY-MM-DD` section in `CHANGELOG.md`.
2. Push the commit to `main`.
3. Release in either of these ways; both work:
   - `gh release create vX.Y.Z --target main --title vX.Y.Z --notes-file <the CHANGELOG section>`, or
   - `git tag vX.Y.Z && git push origin vX.Y.Z`. The workflow then creates the release, using the
     CHANGELOG section as its notes.
4. Check that the **Release** workflow run for the tag succeeded and that `kumo_cloud.zip` is on
   the release: `gh run list -w Release -L 1` and `gh release view vX.Y.Z`.

## The Release workflow (`.github/workflows/release.yml`)

It runs on every `v*` tag push, and by hand (Actions → Release → Run workflow → tag) to rebuild
an existing tag's zip. Keep these properties when editing it:

- **It must not fail when the release already exists.** It creates the release only if
  `gh release view` finds none. Until 2026-12-19 it used `actions/create-release`, which failed
  with `already_exists` on every release made with `gh release create` first. That sent a failure
  email for v1.4.3 and v1.5.0.
- **Every step's output must be produced inside the workflow.** The old upload step read
  `steps.create_release.outputs`, but the create step had no `id`, so no release ever got its zip.
  It now uses `gh release upload --clobber`, which needs no step outputs and can be re-run.
- **It fails on purpose if `manifest.json` does not match the tag.** A failure there means the
  version bump is missing. Fix the bump and move the tag; do not remove the check.
- It needs `permissions: contents: write`.

The Marketplace installs from the repository files, not the zip: `hacs.json` has no
`zip_release`. A failed zip step therefore does not block an install, but fix it anyway.

## Tests

`pytest` (Home Assistant 2026.11.x and `pytest-homeassistant-custom-component`). Lint with
`ruff check custom_components tests`.

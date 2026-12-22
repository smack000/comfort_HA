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

## Private information: scan and redact before committing logs

This repo is public, and a push cannot be fully taken back: GitHub keeps old commits and pull
request refs open. On 2026-12-21 the history had to be rewritten to remove unit serial numbers.
So before committing any log, capture, test output, script or review text:

1. **Redact it.** Replace, do not just shorten:
   - unit and adapter serial numbers: the unit's name (`SECOND_FLOOR`), or `<redacted>`; tests
     use made-up serials (`9999P...`)
   - local paths (drive letters, `/mnt/...`, home and Dropbox folders): a path relative to the repo
   - site, account, device and Home Assistant entry, automation and user ids; MAC and IP
     addresses; Wi-Fi names; computer names
   - passwords, tokens (also JWTs, `eyJ...`), cookies, session ids
   - email addresses, phone numbers, street addresses, coordinates, names of people and businesses
2. **Scan the result**, not only the source: search every file for those patterns and for the
   known real values. Decompress `.gz` files and look inside zips; a plain grep skips them.
3. **Before a push, scan every commit it would publish** (`git rev-list --objects
   origin/main..HEAD`) and the commit messages. A value removed in a later commit is still in the
   earlier one: rewrite the unpushed commits instead.
4. Never write the real values into this repo, not even as a scanner's search list.

If something private was already pushed, stop and tell Jack; do not rewrite pushed history
without a go.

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

## How the cloud reports a unit (read before changing pending commands or the send queue)

`docs/cloud-behavior.md` has the live findings, the protocol research and the working model.
The rules that follow from them:

- A read right after a command returns the command itself (the cloud writes it into the
  record at once, `updatedAt` unchanged). It says nothing about the unit. Only an adapter
  report, `updatedAt` newer than the send, does.
- In heat_cool, reports can be stale for up to about 100 s after a command, and in about
  1 in 11 live trials (7 of 79) the stale report was the last one: the unit stayed on old
  values (2026-12-20). Sending the command again fixed it (3 of 3). The losses come from two
  different commands close together: 2026-12-21, a single command 0 of 167, a pair 5-65 s
  apart 11 of 36, every loss ending on the pair's first command; one more after a mode
  change. The Comfort app sends every tap as its own command and does not guard against
  this, so there is nothing to copy from it. A stale report moves `updatedAt` like any other, so "newest report wins" cannot catch
  it; only reading the record 2-3 minutes after the last send can. The push connection
  missed the stale report in every break-test loss, so the check must read the record.
  Cool and heat showed no stale reports (heat: 24 trials, 2026-12-20).
- The indoor unit has one target temperature; heat_cool is run by the adapter, which keeps
  its own copy of the setpoints. `realValues` in the record holds the unit's reported value
  for a key while a command for it is pending; it empties at the adapter's first matching
  report (0.5-9 s after the send) and was empty at every stale report, so it shows the first
  match, never a later revert. `force_adapter_request` does not produce a report mid-session.
- `hold.py` keeps the pairs apart: in heat_cool, setpoints that differ from the last ones
  sent wait until a GET shows those in a report dated 15.5 s or more after their send, else
  110-120 s (2026-12-21: 0 of 32 lost, 3 of 12 at a fixed 20 s). It is the rule tested live;
  change it only with a new live test. Pushes never release a hold.
- `settle.py` is the check behind it: a heat_cool setpoint command is checked by a GET 180 s
  after the last send and sent again (at most twice) if a setpoint is back on an older value.
  It is the only cover for a return from cool to heat_cool, which lost 10 of 39 whatever the
  wait. Keep both files' rules in step with the doc's section 5.
- `settle.py` also checks an off or mode change sent within 120 s of a heat_cool command: the
  adapter's late second application can turn the unit back on in cool (2026-12-21: 3 times).
  One read, one resend, then it ends, so a person who turns the unit on later is never undone.
  Live: 69 of 69 with it (`ha_break.py --plan off`). An app change made about 40 s after one from
  Home Assistant can still be lost; the record cannot tell the two apart.
- Update the doc when a new test or log analysis changes any of this.

## Tests

`pytest` (Home Assistant 2026.11.x and `pytest-homeassistant-custom-component`). Lint with
`ruff check --select E4,E7,E9,F custom_components tests` (ruff 0.17's default rules add style
findings the code was not written to). If pytest stops on `distutils`, add `-p no:sugar`.
`test_hold.py` runs on a virtual clock; the queue and settle tests turn the hold off (`no_hold`).

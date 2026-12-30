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

## The interface shows what the user asked for (Jack, 2026-12-22)

"With all of the stuff happening in the background to work around adapter bugs, taking user changes
optimistically and only rolling them back later in case of total retry failure seems to be the best
approach to me." And: "Popping the temp back is the kind of stuff the app does - I want to do the best to
reflect user intent in the UI like my statement says".

- A change shows the moment it is made and stays shown while the integration waits, checks or sends
  again. That goes for every kind of change: setpoints, mode, `off`, fan, vane.
- The reported state replaces it only when the change has failed for good (refused, or the last retry
  did not hold), or when someone changed the unit elsewhere.
- A read that shows a command is not the unit's answer while `updatedAt` is no newer than the moment the
  cloud took it (an `off` or a turn-on moves it by itself, at once; a switch between running modes and a
  setpoint do not): the unit's next report can still be from before. Never clear what is shown on such a read.
- A stale report, or a unit that undid a command, is ours to fix in the background. It never makes the
  entity jump back.
- What is shown may differ from what the unit reports. Setpoints to keep, the
  checks, the DEBUG log and diagnostics still work from the raw record. Only a call that depends on
  the current mode (`turn_on`, a temperature without a mode) goes by the mode shown.
- "The Comfort app does it this way" is not a reason to do it here.
- Where this has a cost (a unit that runs for a minute while shown as off), write it in the README.

The code: `device_state` in `coordinator.py`, `Echo` in `pending.py`, `UnitCheck.cover` in `settle.py`, `Hold.overlay` in `hold.py`.

## Private information: scan and redact before committing logs

This repo is public, and a push cannot be fully taken back: GitHub keeps old commits and pull
request refs open. On 2026-12-21 the history had to be rewritten to remove unit serial numbers.
So before committing any log, capture, test output, script or review text:

1. **Redact it.** Replace, do not just shorten:
   - unit and adapter serial numbers: the unit's name (`SECOND_FLOOR`), or `<redacted>`; tests
     use made-up serials (`9999P...`)
   - local paths (drive letters, `/mnt/...`, home and Dropbox folders): a path relative to the repo
   - site, account, device and Home Assistant entry, automation and user ids; MAC and IP
     addresses; Wi-Fi names; computer names; the Kumo account number (`mak` and `baseMAK` in the site list)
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
  Home Assistant can still be lost; the record cannot tell the two apart, unless a read catches the
  app's mode while it is still on its way (`realValues`): that ends the check.
- An `off` back in the record with the command's own `updatedAt` is a turn-on the cloud dropped only if the unit was
  off, or told to be, when the command went out (`UnitCheck.known_off`). Otherwise it is someone's off that the cloud's
  copy of the command covered: never undo it (2026-12-26: 2 of 6 undone before this rule, doc section 3.15).
- Every POST goes through one last look (`gate` in `_deliver`; `still_wanted` is a required argument of
  `send_command`, asked after any wait for the rate limit or a new token). It refuses a request whose commands are no
  longer on the unit's queue (the unit left the account, perhaps to come back under the same serial) or that comes after
  shutdown; a POST that went out before that touches nothing of the unit's afterwards, and neither does a read made at the
  last look for such a unit (`_member`). The last look checks this before its read as well as after. Only a request that
  went out moves the rate limit. Shutdown cancels and waits for every request task and every read after a request
  (`_read_back_tasks`); a cancel anywhere in `_deliver` goes to one handler (`_stopped`): not out yet (`posted` unset) is
  refused, out is cut off. A read started for a unit before it left the account is dropped (`_joined` token).
- Values a call only keeps (`preserve`) are never what it asked for (`asked_for()`): every build of a request takes them
  out and reads them again from `accepted_state` (`_request_for`), at the last look too, after its read. With kept values a
  heat_cool request that sets a setpoint must leave a range the unit takes (`_range_problem`); climate.py refuses a
  one-sided change against the side shown. A plain switch to heat_cool sets none and goes with the unit's pair, as before.
- A request that waited reads the unit right before each try (`wanted` in `_deliver`): every repair, setpoints the hold
  released (not with an off: an off never waits for a read), and setpoints that take heat_cool along after 2 s
  (`LOOK_AFTER`, since the last read); a mode a caller named after 6 s (`LONG_WAIT`). Not sooner: within the 5 s gap an off
  that is dated after the call is usually Home Assistant's own (off, then on again). A repair goes by that read: no longer
  called for, the check judges that same read at once (`_judge`, no second GET: a stale report after it would bring the
  repair back), also with commands waiting: only a repair or read it leaves to do waits for them (after the last resend it ends at once); a failed read counts as a failed check read; a range it would leave that the unit
  does not take (heat not below cool, out of the profile's limits) ends the check (`settle.invalid_range`).
- Held setpoints give way to setpoints set elsewhere: a report in heat_cool with a setpoint the held calls set on a value
  nobody here sent, held or saw in the last 15 minutes drops all of them (`_drop_held_set_elsewhere`, decided in
  `_note_report`, where every read and push enters, so a later stale report does not bring them back), also once released
  and out; they stop showing at once (`set_elsewhere`). A setpoint they only keep follows the app instead. Likewise a mode
  from elsewhere on its way in a read (`watch_copy`) ends any mode check at once, also after the unit confirmed the mode
  sent, unless it can be the copy of a mode of ours whose request went out (`posted`; a repair at its last look has none):
  the record names the mode that POST carried (`posted_mode`, `_copy_of`). Power 0 alone is never such a copy.
- A fan change 25-36 s after a heat_cool setpoint change can bring the older setpoints back (2026-12-26 and 27: 7 of 33;
  0 of 9 at 5 s). A fan change before one does nothing (0 of 30). Only the 180 s check covers it.
- Update the doc when a new test or log analysis changes any of this.

## Tests

`pytest` (Home Assistant 2026.11.x and `pytest-homeassistant-custom-component`). Lint with
`ruff check --select E4,E7,E9,F custom_components tests` (ruff 0.17's default rules add style
findings the code was not written to). If pytest stops on `distutils`, add `-p no:sugar`.
`test_hold.py` runs on a virtual clock; the queue and settle tests turn the hold off (`no_hold`).
On a Windows machine run the tests in WSL from a copy on the Linux disk, not from the mounted
Windows drive: there the real-time tests in `test_send_queue.py` fail at random, a different one each time
(2026-12-22: 1.6.0 failed 7 of 8 runs from that drive and 0 of 9 from the Linux disk).

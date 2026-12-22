# Evidence: the lab runs, the Comfort app test and the break tests of 2026-12-21

Raw logs, analyses and reviews behind sections 3.8 to 3.12 of
[`../../cloud-behavior.md`](../../cloud-behavior.md). Austin units, heat_cool unless a mode
trial, every test setpoint inside heat 15.5-21 C / cool 23-27 C and at least 1 C from the room.
Times in the `.log` files and `updatedAt` are UTC (US Central is 6 hours behind).

Ids are replaced: serials by `<redacted>` or unit names (`SECOND_FLOOR`, `LIVING_KITCHEN`,
`PRIMARY_BEDROOM`); Home Assistant automation ids by `<redacted>`; local paths and Copilot
session ids in `reviews/` by placeholders. No credentials were ever logged.
The largest logs are compressed (`*-run.jsonl.gz`); unpack them with `gunzip -k` before running
`scripts/analyze.py`.

## Files

| File | What |
|---|---|
| `scripts/` | `kumo_lab.py` (the lab: plan, selftest, listen, run, app, restore, guards), `analyze.py`, `lab_supervisor.py` (restores the house if the lab dies), README with the trial design and safety rules |
| `night-dry-*` | dry run (read only), 2026-12-20 22:58 CT |
| `night-20261221T045900Z-run.*` | first start of the overnight run; stopped itself after 4 minutes, taking half-written records for another writer (everything restored and verified) |
| `night2-20261221T053151Z-run.*` | the overnight run, 05:41-12:34 UTC: ab (single, double, one-sided sends), t4 (pairs by gap), modes; rc 0 |
| `night2-analysis.txt` | `analyze.py` over both runs. Its bounce count (5) is wrong; use the reviews' counts |
| `app-20261221T135405Z-app.*` | the Comfort app test, Second Floor, 14:04-14:19 UTC |
| `hold-dry-*` | dry run of the hold test (read only) |
| `hold-20261221T143322Z-run.*` | the hold test, 14:33-21:04 UTC: pairs, bursts, returns from cool; rc 0 |
| `hold-analysis.txt` | `analyze.py` over it, with the decision rule set before the run and its verdicts |
| `break-20261221T234616Z-run.*` | the first break test of the integration at Austin, 23:46-02:48 UTC, 87 trials, before the off/mode check; rc 0 |
| `break2-20261222T025502Z-run.*` | the second, off and mode changes, 02:55-05:41 UTC, 69 trials, with that check; rc 0 |
| `*.intent.jsonl`, `*.status.json`, `*.supervisor.json` | the run's journal of what it changed, its last status, and the supervisor's verdict |
| `reviews/` | the brief (`night2-results-brief.md`, corrected), Fable's and Copilot's independent analyses of night2 (`fable-night2.md`, `copilot-night2.txt`), the hold proposal and both answers (`proposal-smart-hold.md`, `fable-smart-hold.md`, `copilot-smart-hold.txt`), and Copilot's test for changing its mind (`copilot-mindchange.txt`). For the hold test: the brief (`hold-results-brief.md`; `fable-holdplan.md` section A corrects three of its sentences), both plans (`fable-holdplan.md`, `copilot-holdplan.txt`), the merged one (`merged-plan.md`), both answers to it (`*-crossreview.*`), both code reviews (`*-holdimpl.*`) and the recheck of the fixes (`copilot-holdfix.txt`) |
| `ha/` | 10 days of Home Assistant history for the three climates, the 2026-12-20 16:25 all-units change, and the integration's own DEBUG log during both break tests (`ha-core-kumo-*.log.gz`, times US Central, serials replaced by unit names) |

## What the logs show

1. **A single command was never lost: 0 of 167**, though 99 of 167 had a brief stale report,
   all fixed by 101.7 s (`night2-*-run.jsonl`, ab phase and t4 resets).
2. **A pair of different commands 5-65 s apart was lost 11 of 36 times, always ending on the
   first command** (t4 phase: 18/24, then 17/25, then 15.5/26.5). By gap: 5 s 1 of 12, 20 s
   5 of 12, 65 s 5 of 12, about 243 s 0 of 4. The first command came back 10.2-36.1 s after
   the second, usually heat first, then cool 5 s later.
3. **What separated losses was whether the first command's delayed second application had
   shown before the second was sent** (0 of 8 lost when it had, 11 of 28 when not). No field
   of the record separated them; `realValues` was empty at every revert.
4. **One single command was lost after a mode change**: Primary Bedroom, cool, then heat_cool
   15.5/26.5 in one call; it ended on its cool-mode setpoints 17/25 (`m-cool return`).
5. **Half-written records:** a 1 Hz read can catch a report's values with the old `updatedAt`
   (266 of 272 such changes resolved to a new stamp about 1 s later).
6. **The Comfort app sends every tap as its own command, and shows reverts without
   correcting them** (`app-*.log`): 80 to 78 F went out as 79 and 78 2.2 s apart, and the unit
   reported 79 again 15.6 s later; 76 F, set later, was followed by a stale 79 at +69 s that
   fixed itself 5.5 s later. Final state 76 F, correct.
7. **Holding the second command worked: 0 of 32 pairs lost, 3 of 12 at a fixed 20 s** (0 of 8 at
   110 s, 0 of 12 at 160 s). All three losses widened the range and ended on the first command.
8. **Bursts of one-key taps lost nothing, held or not** (0 of 28 held, 0 of 3 unheld and one
   unscored: the unit went back to the value from before the burst for 3.5 s, and the lab took
   it for another writer; `living_kitchen h44`).
9. **A return from cool to heat_cool lost 10 of 39**, 6 of 19 after 60 s and 4 of 20 after 300 s,
   each time on cool's setpoints.

10. **The integration, break-tested through Home Assistant:** 87 trials, 81 right, 2 lost
    returns from cool repaired, 4 wrong: an off undone or its setpoints lost (2), an app change
    40 s after Home Assistant's lost (2) (`break-*`).
11. **With the off/mode check: 69 of 69 right** (`break2-*`). Two units turned themselves back on
    in cool after an off, and the check turned both off again (Home Assistant log, 22:50:19 and
    23:14:06 CT, "dropped a command").

`scripts/` changed after the hold run: a late report of an old command is no longer logged as
another writer (`late_revert`), and the analysis names mixed pairs. No count changed.

The house was restored after each run: units on heat_cool 15.5/26.5 C (60/80 F), verified on
a fresh connected report; both vacation automations back on, read back; the temporary
failsafe automation deleted, read back.

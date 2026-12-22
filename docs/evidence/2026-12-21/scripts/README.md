# Lab scripts, 2026-12-21

| File | What it does |
|---|---|
| `kumo_lab.py` | The lab: `plan`, `selftest`, `listen`, `run`, `app`, `restore`, `guards`. Its docstring has the detail. |
| `lab_supervisor.py` | Starts `kumo_lab.py` as a child process and watches it from outside. |
| `analyze.py` | Tables from the `.jsonl` output. |
| `ha_break.py` | Break test of the integration through Home Assistant's services, with `kumo_lab.py`'s guards, failsafe and restore. `ha_break.py OUT --apply [--plan off] --minutes N --failsafe-hours N`, credentials on stdin. Outcomes: `ok`, `repaired` (right at the end, after a check sent it again), `WRONG`. |

Nothing here writes without `--apply`. That includes `restore`: without `--apply` it reads the
units and prints what it would send.

## The unattended run

Credentials are JSON on stdin (`username`, `password`) and are never written anywhere. Start the
run through the supervisor, so that something outside the run can restore the house:

```
... | python lab_supervisor.py OUT -- run OUT --apply
```

Phases, in order: `ab` (single, double, one-sided sends), `t4` (two sends, by gap and by phase
of the adapter's 60 s tick), `modes` (heat and cool as controls). Planned time: 15 min preflight,
172 + 212 + 33 min of trials, 15 min restore, 447 min in all; no test send after minute 520 of 540.

The run ends with every unit it touched on heat_cool 15.5/26.5 °C (60/80 °F in Home Assistant),
verified on a connected report newer than the restore command, and both automations back on,
read back. Exit code 0: all verified. 2: stopped early, all verified. 3: something is not
verified; the last lines say what.

## Phase `hold` (the second night)

Question: when a command follows another, is it safe to send it as soon as the earlier one's
second application has been seen, or must it wait a fixed 160 s? Asked for two workloads: a
pair of two-setpoint commands, and a burst of one-key `spCool` taps as the Comfort app sends
them (app test of 2026-12-21: every tap its own command, 1-2 s apart, and a revert that went
two commands back). Run it alone:

```
... | python lab_supervisor.py OUT -- run OUT --apply --phases hold \
      --units second_floor,living_kitchen,primary_bedroom --optional ""
```

`python kumo_lab.py plan --phases hold --units second_floor,living_kitchen,primary_bedroom --optional ""`
prints each unit's order and the minutes. Planned: 15 min preflight, 393 min of trials expected
(419 if every smart trial waits to +120 s), 15 min restore: 449 min at most, against a last
test send at minute 520 and the failsafe at minute 600. Left as an optional unit, Living/Kitchen
first makes its 3 min probe.

Second Floor and Living/Kitchen run 48 trials each, order shuffled per unit: 32 pairs and 16
bursts. Every trial starts from a first pair held 180 s and verified on the adapter's report
(nothing is sent if the unit already reports it; the 180 s are still waited). A trial that
cannot run (room out of range, first pair not verified, a send refused) is logged and tried
once more at the end of the queue.

**Pair trials**: P held 180 s, then X, then Y, which exists from X+20 s. Half of each arm runs
18/24 -> 17/25 -> 15.5/26.5, half the reverse. Room 19-23 C.

| Arm | Per unit | When Y goes out |
|---|---|---|
| `smart` | 16 | At the first GET whose `updatedAt` is strictly newer than every stamp before it, dated 15 s or more after the X POST (plus 0.5 s for the clock offset), with both setpoints on X, `realValues` empty, the unit connected, on and in an auto stage. Never before X+20 s. Otherwise at X+110 s; while an off-target report (at any time after X) is unresolved, at the next such match or X+120 s. |
| `fixed160` | 6 | X+160 s, whatever the reports say. Never skipped because X looks unsettled. |
| `flat110` | 4 | X+110 s, whatever the reports say. |
| `ctl20` | 6 | X+20 s. The control that must lose. |

(`pilot`, the early-resend arm, is still in the code but has 0 trials: `--hold-n`.)

**Burst trials**: `spHeat` stays 15.5. Cool 26.5 held 180 s, then four `spCool`-only taps 26 /
25.5 / 25 / 24.5 asked for at +0 / 2.2 / 23 / 24.2 s (half of each arm); the other half is the
mirror, 24.5 held, then 25 / 25.5 / 26 / 26.5. All values are inside the cool band 23-27; the
room margin (1 C) needs a room of 23.5 C or less, the trial asks for 16.5-23 C.

| Arm | Per unit | What is sent |
|---|---|---|
| `burst-smart` | 8 | Tap 1 at once. A tap asked for during a hold replaces any tap still waiting (`merged_into`); the newest goes out when the hold on the last send ends: the detector's match on that send (no +20 s floor; the match itself is dated 15.5 s or later), else +110 s, +120 s while off target. Two or three commands reach the unit. |
| `burst-fixed160` | 4 | Tap 1 at once, the newest tap 160 s later. Two commands. |
| `burst-flat110` | 2 | Tap 1 at once, the newest tap 110 s later. Two commands. |
| `burst-replay` | 2 | All four taps, each when asked for, no hold: what the app does. Reported, not judged. |

The detector is fed by GETs only (the poll: once a second for 25 s after a send, then every 5 s,
the same in every arm). A push never reaches it. A change of values under an unchanged stamp is
logged (`same_stamp_change`) and ignored. A stamp dated after the read that carried it, or a
missing clock offset, cannot release. The rule is checked once more at the moment of the POST,
after the pre-send GET; an off-target report there withdraws the release.

Log lines: `hold_tap` (when a tap was asked for; `merged_into` when a later tap replaced it),
`send` (when it went out), `get` (receipt time and stamp of every read), `hold_detector` (every
transition; `cmd` is the command of the burst it watches; `back` on an off-target report is how
many commands back its values come from: 1 is the command before the newest, `None` a value no
command of the trial asked for), `hold_release` (reason: `detector`, `cap110`, `cap120`, or
`clock`; the gap between the first and the last POST start; seconds saved against 160; the taps
with asked/sent/merged; `shadow`, what the smart rule would have done first in that arm),
`hold_revert` (a new report off the target after the last send, with `back`), and `trial_end`
with both scoring reads (`ends`, each with `back`), taken before any forced read or repair.

**Mode returns** (every other unit, here Primary Bedroom; 20 per dwell): auto 17.5/24.5 held
180 s and verified, cool 17/25, then one combined auto 15.5/26.5 after 60 or 300 s. Not part of
the rule.

**Scoring.** Two ordinary GETs, 180 and 200 s after the start of the last POST. A read counts
only if it carries a report newer than the one read before that POST, dated after it, with the
unit connected, on and in an auto stage, no change under an unchanged stamp pending and no
other writer seen. **Loss: any wrong value at either read**, whichever older command it comes
from. Ok: both reads count and are right. Anything else is unknown, never ok. A forced read
follows only a trial that is not ok, and never changes the outcome.

**Decision rule** (`analyze.py` prints it twice, once for pairs and once for bursts, each line
PASS, FAIL or NOT REACHED, then a verdict per workload; neither workload qualifies the other):

| | Pairs | Bursts |
|---|---|---|
| 1. smart: 0 lost (all ok; an unknown trial is not ok) | of 32 | of 16 |
| 2. smart: 0 lost among the detector releases (per path: detector, cap110, cap120) | | |
| 3. fixed160: 0 lost | of 12 | of 8 |
| 4. the +20 s pair controls: at least 2 lost of 12 (else the night could not lose commands) | shared | shared |
| 5. flat110: no loss in a trial where the smart rule would also have sent at +110 s | | |
| 6. smart: last send before +110 s after the first | 20 of 32, 8 of 16 per unit | 10 of 16, 4 of 8 per unit |
| 7. smart: against the same unit's fixed160 trials, a median of 70 s and a mean of 65 s saved | | |
| 8. smart: against the same unit's flat110 trials, a mean of 15 s saved | | |

The speed minimums in line 6 are the first design's 30 of 48 and 12 of 24, scaled to the new
counts. Verdicts: all pass -> accept the smart hold for a monitored rollout on these two units,
for that workload. One smart loss with fixed160 clean -> keep 160 s. No loss but 6-8 not met ->
no switch. A count not reached, a fixed160 loss, or fewer than 2 control losses -> inconclusive.
The counts are fixed before the run and are not shrunk afterwards.

## If the run dies

Every test setpoint stays inside the safe band: heat 15.5 to 21 °C, cool 23 to 27 °C, never
within 1 °C of the room reading. A run that dies in the middle therefore leaves the units on
sane values and in heat_cool, heat or cool; the house is not at risk while it waits for the
restore. What a dead run does leave behind is the two vacation automations turned off.

Two things cover that, and neither depends on the other.

### 1. The supervisor (this machine)

`lab_supervisor.py` is a separate process: it shares no event loop, log or connection with the
run. It reads two files the run writes:

- `OUT.status.json`, the heartbeat: written whole every 30 s, through the same redaction as the
  log, with the run's pid.
- `OUT.intent.jsonl`, the journal: one line, synced to disk, before each guard-off call, before
  the failsafe automation is created and before each unit's first command.

A heartbeat more than 10 minutes old: the run gets SIGTERM (which starts its own restore), up to
25 minutes, then SIGKILL. The run counts as finished only on a terminal status from that exact
child: its pid, phase `done`, the exit code the child really returned (0 or 2), no guard off,
nothing unverified. An in-progress status never counts. Anything else is recovered once, in two
steps:

1. `kumo_lab.py guards OUT-supervisor-guards --apply`: both automations on, read back. It talks
   to Home Assistant only, so it works when the cloud login does not.
2. `kumo_lab.py restore OUT-supervisor --apply --units ...`: heat_cool 15.5/26.5, verified. The
   units are those in the journal. If the journal is missing, unreadable or has no start line
   from this child, every unit the run was given is restored.

Both steps get the run's own `--ha-sites`. No recovery happens if the run was started without
`--apply`. A step that runs out of time is stopped and reaped. The outcome is in
`OUT.supervisor.json`; exit code 3 means a person has to look. It does not retry. By hand:

```
python kumo_lab.py guards OUT-manual-guards --apply
... | python kumo_lab.py restore OUT-manual --apply --units second_floor,primary_bedroom,living_kitchen --optional ""
```

### 2. The failsafe automation (in Home Assistant at Austin)

The supervisor dies with this machine or the WSL session. For that case the run creates a
temporary automation in Austin's Home Assistant right after the guards go off, and reads it
back: id `kumo_lab_failsafe_<fire time>`, alias "Kumo lab failsafe (temporary)". It has one time
trigger at the run's start plus 10 hours (`--failsafe-hours`), valid for that date only. It
turns both guard automations on, sets the three thermostats to heat_cool, waits 30 s, sets them
to 60/80 °F, and notifies nobody.

The run deletes it at the end, after its own restore is verified, and checks that it is gone. If
anything is not verified, the run leaves it in place and says so. After a supervisor recovery it
also stays (it fires once and sets the state the house is already in); delete it by hand in
Settings > Automations if it is not wanted. A dry run prints the automation it would create.

## When the run stops itself

Besides a unit going offline, three failed reads, a 429, or another writer on the account, the
run stops sending and restores when:

- the log, the status file or the intent journal cannot be written (a run that cannot record what it does must not
  go on; the restore does not depend on the log);
- vacation mode, an automation or a unit's baseline changed between the first look and the
  moment the guards would go off (nothing has been written at that point);
- its task is cancelled or it gets SIGINT, SIGTERM or SIGHUP.

Each send is checked against a GET made two seconds before it: connected, a finite room reading
from a report less than 30 minutes old and not stamped in the future, both setpoints in the band
and clear of the room. A GET that was overtaken by a later one is not used. The login is renewed
before that GET, not after it. At the moment the POST goes out, with no wait in between, the stop
flag, the cutoff, the age of the newest reading (10 s) and the same checks run once more. After a
401 the POST is not repeated until all of that has passed again.

## Why `hacmp` is not in the default phases

`hacmp` sends through Home Assistant with the lab's own socket off and on, to see whether an
open socket changes the outcome. It is still in the code (`--phases ab,t4,hacmp,modes`), but it
is not safe or meaningful to run unattended:

- The lab cannot stop Home Assistant's own send queue. A service call that was accepted can be
  sent, or sent again by the integration's settle check, after the lab has stopped and restored.
  A late write of that kind would land after the final verification.
- "Socket off" is not a property of one unit. Sockets subscribe per account; while any lab
  connection is open for another unit, or the integration's own connection is up, no unit is
  "Home Assistant only". The phase now uses one condition for all units per block, but the
  integration's connection is still there, so the comparison stays weak.

Run it attended, with someone able to check Home Assistant afterwards.

## Reading the output

- `OUT-<run>.jsonl`: one JSON object per line; `OUT-<run>.log`: the same, short. Serials, user
  and site ids, tokens, names and addresses are replaced before anything is written.
- Events the lab does not know (anything but a `device_update` for one of our units) are logged
  as structure only: the event name, the argument count, the keys, the fields that also occur in
  a device record, and for every other value its type and length (`<str 24>`). Unknown text and
  values are not kept.
- Outcomes are correct, wrong or unknown. `analyze.py` never counts unknown as false: a fraction
  is hits over known, with `?n` for the unknown ones. The S/D permutation test shuffles labels
  inside each run, unit and block.
- A GET made after a POST can show the command laid over an older report (`updatedAt` does not
  move). Such a record is marked `echo_only` and is never an end state or a match.
- The watch of a trial is scored on what was seen up to its end GET. The forced read comes after
  and is kept apart, with every candidate (`snapshot`, `newer`, `forced`). It is what the adapter
  reported when asked; it does not prove what the indoor unit does.
- t4 cells: a settled control whose 17/25 was not verified is not run; a trial whose gap came out
  more than 1 s off the plan is left out of the gap cells and counted.

## Known analysis gaps (to fix before the results are read, not before the run)

The raw `.jsonl` keeps every GET, push and send, so these can be redone from it afterwards. Until
then the tables of `analyze.py` overstate what is known in these cases:

- **Fixed 2026-12-21 (evening):** a GET that shows the next report's values a moment before its
  stamp (`half_written`) no longer makes that report "sources disagree" in `score()`; the
  record-only tally counts both `persistent_by_record` and `record_stale`; the mode marker is
  labelled as one setpoint of the old auto pair, which is what it tests.
- **Coverage.** A trial counts as watched if any report row exists. A socket gap, a window with
  no usable report, or a blackout noticed only after the trial ended should make "no bounce"
  unknown. The `socket_silent` and `socket_gap` lines give the intervals to back-mark.
- **End GET with a conflicting stamp.** The same-stamp check (GET and push disagree) is applied
  to the watch, not to the end GET or the recheck.
- **GET-only against adapter outcomes.** `newer_by_get` can stand in for the adapter's answer in
  the recheck, and a correct GET without an adapter answer is called `recovered`. These should be
  kept apart from outcomes the adapter reported.
- **D's gap.** `gap_got` is logged on each D trial (planned 10 s) but no table filters on it yet.
- **Tick fit.** Only reports more than 110 s after the last send to that unit count as idle. The
  loopback and simulated clocks do not prove the phase labels against the real cloud's clock.
- **Sanitizer.** Redaction is by key rules, known values and patterns; unknown events are reduced
  to structure. It is not a fixed schema: an opaque identifier under an unknown key in a device
  record could pass. The output stays local and untracked and must be scrubbed before any commit.

## The app trial

`kumo_lab.py app OUT --apply` (Second Floor only): preflight, guards off, baseline verified,
then it waits for the go file `docs/evidence/2026-12-21/app_go`. It watches for 600 s from the
moment the cool setpoint changes and restores. It can also go through the supervisor.

## Selftest

`python kumo_lab.py selftest /tmp/x` runs every phase and every way out against a simulated
cloud and Home Assistant, the fault tests, the replay fixtures, and the real HTTP and socket
clients against a server on 127.0.0.1. Last, it runs the real supervisor, run and recovery
commands as separate processes against that server, kills or freezes the run at the worst
moments, and checks the simulated house afterwards. It touches no network beyond 127.0.0.1.


## Change after the first live start (2026-12-21 05:13 UTC)

The first live run stopped after 4 minutes on "3 commands from another writer". They were stale
adapter reports: the cloud writes a report's setpoints into the record a few milliseconds before
its `updatedAt` (seen: values at a read ending 05:12:08.740, stamp 05:12:08.735), so the 1 Hz
poll caught each stale report mid-write. Every unit was restored and verified, guards back on,
failsafe deleted.

Now a value change under an unchanged stamp is logged as `unstamped_change` and judged on the
next reads: `half_written` if the stamp then moves to a time no later than that read plus 1 s,
otherwise `foreign_write`. A command from another client can be reported within 0.4 s, so the
two can still be confused; the label is a hint for the analysis, not proof. The night run is
started with `--foreign-limit 1000`, so no label stops it; contamination is judged afterwards
from these rows and Home Assistant's history.

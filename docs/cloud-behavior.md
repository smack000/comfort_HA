# How the Kumo Cloud reports a unit, and why commands get lost

What we know from live tests at Austin (2026-12-20, Second Floor, a PVA-A18AA7 air handler
with the PAC-USWHS002-WF-2 Wi-Fi adapter, firmware 02.08.30), from Austin's Home Assistant
logs (Dec 8-20), and from published work on the unit's serial protocol. Each claim says how
it is known. Keep this file current: it is the reason behind the pending-command and
send-queue rules, and the next change to them should start here.

## Summary

- The cloud keeps **one record per unit, written by two parties**: a command from us writes
  its values into the record at once, and every report from the unit's adapter overwrites the
  whole record. `updatedAt` moves with an adapter report, and with a command that turns the
  unit on or off (section 3.13).
- So **a read right after a command shows our own command back**, not the unit. Only a
  report (`updatedAt` newer than the send) says anything about the unit.
- **In heat_cool (Kumo Auto), reports can be stale for up to about 100 s after a command,
  and a command can be lost.** In 29 of 37 heat_cool trials a report 8-99 s after a command
  carried a setpoint from before it, usually fixed by the next report 5 s later. In **4 of
  the 37 the stale report was the last one and stood for 80-140 s until the trial ended: the
  unit stayed on old values**, after a single combined mode-plus-setpoints call too (a fifth,
  kp E3.1, went stale 3 s before its trial ended, so it is not counted). A break test lost 3
  more in 42 trials, still wrong in forced reports 12-15 minutes later: **7 of 79 heat_cool
  trials lost in all, about 1 in 11.** Every loss had its stale report within 99 s of the
  last send, but most watches ended 100-120 s after it, so a later stale report is not ruled
  out (the Austin logs show one at 107 s).
- **Sending the command again fixed every loss it was tried on (3 of 3).**
- **The long-lived push connection missed the stale report** in all three break-test losses;
  only a new connection (or a read of the record) showed it.
- **In cool mode (5 trials) and heat mode (24 trials): no stale report within 180 s of a
  send, and nothing lost** (section 3.7; one heat report of an older setpoint came 187 s
  after a send, outside any watch, and was replaced 6 s later, so whether it would have
  stayed is unknown). The staleness belongs to the adapter's dual-setpoint Auto logic, which
  keeps its own copy of the setpoints.
- **A stale report looks exactly like a fresh one**: it moves `updatedAt` and arrives by
  push. "Newest report wins" is what loses these commands. The record's `realValues` marks
  a command the adapter has not yet matched, but it empties at the first matching report
  (2-9 s after a send), and **all 18 heat_cool stale reports logged with it came after it
  had emptied** (section 3.7). The Comfort app's flashing fits it; the app is fooled the
  same way (section 3.3).
- The indoor unit holds **one** target temperature. Kumo's dual-setpoint Auto (heat_cool) is
  done in software, almost certainly in the adapter, which drives the unit in heat or cool
  with one setpoint and reports `autoHeat` / `autoCool` for which half it is driving.
- **Losses come from two different commands close together** (2026-12-21, section 3.8): a
  single command was lost 0 of 167 times, a pair 5-65 s apart 11 of 36 times, and every pair
  loss ended on the pair's first command. All 7 losses of 2026-12-20 had a different command
  5-60 s before. The one exception is a return to heat_cool after a mode change (1 loss).
- **The Comfort app sends every tap as its own command and does nothing about a revert**
  (section 3.9): a change of two degrees is two commands two seconds apart, and the app showed
  the revert. There is no app method to copy.
- **Holding the second command until the unit reports the first one's setpoints 15 s or more
  after its send, or 110-120 s have passed, lost 0 of 32 pairs** where pairs 20 s apart lost 3
  of 12 the same day (section 3.10). The integration does this (`hold.py`).
- **A return to heat_cool from cool lost 10 of 39**, after 60 s and after 300 s in cool alike,
  always ending on cool's setpoints. Waiting does not help there; only checking the unit's
  record once the reports have stopped, and sending again if it is wrong, does (`settle.py`).
- **The late second application can undo an `off` too:** the unit turns itself back on, in
  cool, 50 to 99 s after the heat_cool command (3 times on 2026-12-21, sections 3.11
  and 3.12). The integration checks an off or mode change sent within 2 minutes of a
  heat_cool command, and sends it again once.
- **Not covered: a change made in the app about 40 s after one from Home Assistant** can be
  lost the same way (2 of 3, section 3.11). Home Assistant cannot tell that from a change
  back, so it shows what the unit reports and does nothing.
- **A fan change 25 to 36 s after a setpoint change can lose the setpoints** (7 of 33, 2026-12-26 and 27, sections 3.15
  and 3.16). The 3-minute check sends them again.
- **An off in the app can be hidden by the cloud's copy of a command sent just after it**, and looks like a dropped turn-on
  when that copy is taken back (section 3.15). An off is undone only if the unit was already off when the command went out.

## 1. What the cloud record is

Confirmed (live, many times):

- `POST /v3/devices/send-command` writes the commanded values into the cloud's record of the
  unit immediately. `GET /v3/devices/{serial}` about 1 s later returns them with the **old**
  `updatedAt`. Proof that this is our write and not the unit: after an auto command the read
  shows `operationMode: "auto"`, which only a command writes; the unit itself always reports
  the stage, `autoHeat` or `autoCool`.
- Each adapter report replaces the record and moves `updatedAt`. The first report after a
  command comes about 0.3-5 s after the send. After a command the adapter reports in a burst
  on a 5 s grid (seen at xx:x1.6 and xx:x6.6 every time), then stops.
- **An idle unit does not report.** Second Floor's `updatedAt` stayed at 13:22 local for over
  an hour while nothing was sent. A command that changes nothing still makes the adapter
  report (1.2 s after it).
- Reports arrive by push (Socket.IO `device_update`, the same event the Comfort app uses) at
  the moment `updatedAt` moves; the 60 s poll sees the same record later.

Fields of the record (full dump from diagnostics): power, operationMode, spHeat, spCool,
spAuto (null), fanSpeed, airDirection, roomTemp, humidity, updatedAt, connected,
lastStatusChangeAt (changes only on connect/disconnect), previousOperationMode,
scheduleOwner ("adapter"), scheduleHoldEndTime, statusDisplay, unusualFigures,
twoFiguresCode, runTest, activeThermistor, tempSource, mhk2DisconnectedAt, isHeadless, and
model data. The HA diagnostics dump leaves out **`realValues`**, which the API record has
(found in the heat test, section 3.7): **while the adapter has not matched a command, it
holds the unit's last reported value for each key that differs**, and the report that
matches empties it. Reports in between move `updatedAt` and fill `realValues` without
overwriting the commanded value. Once it is empty, nothing separates what was asked for
from what the unit has, and a later report overwrites the record, stale or not.

## 2. What the hardware can do (research)

- The adapter plugs into the indoor unit's CN105 port, a 2400 baud 8E1 serial link whose
  protocol has been worked out by people building ESP32 replacements.
- A set packet (`0x41`, type `0x01`) carries a bitmask of what changes (power, mode,
  temperature, fan, vane, direction) and **one** temperature field. The status reply
  (`0x62`, type `0x02`) carries one "temp set". The unit acknowledges a set with `0x61`.
  No packet for a second setpoint is known.
  ([Eydam CN105 protocol](https://eydam-prototyping-smart-home.readthedocs.io/en/latest/CN105_protocol.html),
  [SwiCago wiki](https://github.com/SwiCago/HeatPump/wiki/Mitsubishi-protocol))
- The unit's own AUTO keeps one setpoint with about a 2 degree band
  ([CN105ESPHome discussion 416](https://github.com/MitsubishiCN105ESPHome/MitsubishiCN105ESPHome/discussions/416)).
  The ESP32 projects build heat_cool in firmware: the unit runs HEAT with the low setpoint or
  COOL with the high one
  ([discussion 384](https://github.com/MitsubishiCN105ESPHome/MitsubishiCN105ESPHome/discussions/384)).
- Mitsubishi's manuals: kumo cloud Auto "uses a dual setpoint", "switches between heating
  and cooling, based on these setpoints", and "is not compatible with the single-setpoint
  Auto mode available on other controllers"
  ([technician manual 2.22](https://www.mitsubishitechinfo.ca/sites/default/files/TM_Kumo_Cloud_2.22_ver.13_FINAL-2-20250917.pdf),
  [owner manual](https://cdn.agilitycms.com/mesca/kumo_cloud_owner_manual-wifi.pdf)).
- How the adapter reaches the cloud (Austin gateway's connection table and a 4-packet
  capture, 2026-12-21 18:03 UTC): each of the three adapters holds **one long-lived TCP
  connection that it opened itself, to port 8883** (the usual MQTT-over-TLS port) on AWS
  us-west-2 servers (two adapters share one). The
  payload is TLS (records start `17 03 03`: TLS 1.2 application data), so the content can't be
  read on the network. No inbound port is used: the cloud sends commands down this connection.
  The local API (pykumo) needs a `cryptoSerial` that `/v3/devices/{serial}/status` no longer
  returns for this account (pykumo issue 78), so the adapters can't be read locally either.
- Not found anywhere: how the Kumo adapter itself sequences commands to the unit, or how the
  Comfort app knows a change is still being applied (it shows the change flashing until
  then).

## 3. Live results

### 3.1 Single commands and pairs through Home Assistant (2026-12-20, 13:44-14:40)

Writes through Home Assistant (so a second command goes out at least 5 s after the first);
the raw unit record (no pending-command overlay) read once a second from the device's
diagnostics. All in heat_cool, the unit in `autoHeat` throughout, room 21 C, setpoints in a
60-80 F band so the unit did not run.

| Trial | Commands (spHeat/spCool, C) | Stale report, after the last command | Stale value | Fixed by the next report? |
|---|---|---|---|---|
| A1 | 16/26 | +21 s | spCool 26.5 (before the command) | yes, 5 s later |
| A2 | 16.5/25.5 | none seen | | |
| A3 | 17/25 | +66 s | spCool 25.5 (before) | yes |
| A4 | 17.5/24.5 | +56 s | spCool 25 (before) | yes |
| B1 | 16/26, then 17.5/24.5 at +5 s | none seen | | |
| B2 | 16.5/25.5, then 18/24 at +5 s | +26 s | **16.5/25.5, the first command** | **no: the unit stayed there (lost command)** |
| B3 | 17/25, then 15.5/26.5 at +8 s | +8 s, +63 s | spHeat 16.5, later spCool 25.5 (before the pair) | yes, each |
| B4 | 17.5/24.5, then 16/26 at +12 s | +50 s | spCool 26.5 (before) | yes |
| B5 | 18/24, then 16.5/25.5 at +20 s | +21 s | spCool 26 (before) | yes |
| B6 | 15.5/26.5, then 17/25 at +30 s | +66 s | spCool 26.5 (the first command) | yes |
| B7 | 16/26, then 17.5/24.5 at +45 s | +20 s after the first | spHeat 17 (before) | no; replaced by the second command |
| B8 | 16.5/25.5, then 18/24 at +5 s | +55 s | spCool 24.5 (before) | yes |
| B9 | 17/25, then 15.5/26.5 at +8 s | +33 s | spCool 24 (before the pair) | yes |

The stale value is a setpoint from before the latest command: sometimes the value before the
whole pair, sometimes the first command of the pair. Mostly the inactive setpoint (spCool,
while the unit is in autoHeat), but the active one too (B3, B7, B2).

B10 (64/76, then 61/79 at +20 s): the second command was reported at +1 s, then at +11 s
the first command's values, which stayed. C1-C3 (heat, then heat_cool, then setpoints at
+5 s) and D1-D2 (one combined heat_cool call from heat) all had stale reports; **D2, a
single combined call, ended on the values from before it.** Totals for this probe: 21
command trials, 17 with a stale report, 3 lost (B2, B10, D2).

### 3.2 Second cloud session (2026-12-20, 14:41-15:32)

A separate login (the same account; the integration's own session was not disturbed and no
429 was returned in 1523 reads), sending straight to the cloud so gaps under 5 s were
possible, reading the record once a second for the first 20 s after each command and every
3 s after, and logging every Socket.IO event with its payload.

- **Idle:** 5 minutes with no command: no report, no event.
- **heat_cool, singles (E1, E3):** 5 of 6 had a stale report (+10 to +95 s). E3.1 ended
  on a stale report: 16.5/25.5 sent, the report at +79.6 s showed spCool 24.5 from before
  it, but the trial ended 3 s later, so whether it stayed is unknown (not counted as lost).
- **heat_cool, pairs 1-20 s apart (E2):** 4 of 7 had stale reports. **E2.5 (gap 20 s) was
  lost**: the second command was reported at +2 s after it, then two reports with the
  first command's values, the last one staying.
- **Mode change then setpoints (E4):** 3 of 3 had stale reports, all fixed; one stale
  report mixed the first command's spHeat with the second's spCool.
- **cool mode (E5):** 4 setpoint changes plus the switch to cool: **no stale report.**
- **Back to heat_cool after cool mode (restore):** the first reports showed **17.5/24.5,
  the setpoints of the last heat_cool trial ten minutes earlier**, then the cool-mode
  values, then the commanded 15.5/26.5 at +63 s. So the adapter's Auto logic keeps its own
  setpoints, which commands sent in cool mode did not update.
- **Forcing a report** (`force_adapter_request`, `iuStatus`) produced nothing in 20+ tries
  mid-session; it answered only right after subscribing.
- **Events:** every push was `device_update`, plus one each of `subscribed`,
  `device_status` and `profile_update` at connect. No acknowledgement or "applying" event
  for a command. In all 71 reports `statusDisplay`, `unusualFigures`, `twoFiguresCode`,
  `runTest`, `previousOperationMode`, `scheduleHoldEndTime` and `scheduleOwner` never
  changed.

### 3.3 A change made in the Comfort app (2026-12-20, 16:22)

Jack changed setpoints on all three units in the Comfort app while the second session listened
to Second Floor only (cool setpoint 26.5 to 25.5 C, the unit in autoCool):

- Opening the app made the adapter report (at 16:22:01 and :03, with `profile_update`
  events): `force_adapter_request` works as part of the subscribe sequence the app sends on
  open, though not on its own mid-session.
- The app's write behaved like ours: the record showed 25.5 at once with the old
  `updatedAt`, then adapter reports at +2.5 s and +7.5 s. **The app stopped flashing after
  about 7 s, at the second report.** No acknowledgement event came.
- **The app's change went stale too:** a report at +43 s showed the old 26.5, fixed at +48
  s. So the app has no other way of setting Auto setpoints, and it is fooled the same way:
  it stops flashing before the stale report.
- `previousOperationMode` changed for the first time in any test (`unset` to `autoCool`), at
  the stale report. Meaning unknown.

### 3.4 Earlier the same day (reproduction test, mode change then setpoints)

Heat, then heat_cool (a mode command carrying the old setpoints), then new setpoints 5 s
later. 13:02: command 1 spHeat 15.5, command 2 spHeat 16.5. The unit reported 16.5 at
19:02:36Z, then **15.5 at 19:02:56Z (a real report: `updatedAt` moved, push at that moment)
with spCool from command 2**, then 16.5 again at 19:04:06Z with nothing sent. All 5 trials
ended right.

### 3.5 Austin history (Dec 8-20 logs)

- 11 of 99 commands bounced: the old value was reported again 60-107 s after the send, and
  Home Assistant showed it.
- Two lost commands, both a mode change with copied setpoints followed 5 s later by new
  setpoints: Dec 14 19:00 Primary Bedroom ended 21.5/23 instead of 19.5/22.5; Dec 18 17:30
  Second Floor stayed 24.5/21 instead of 23.5/20 for 90 minutes. Both ended on the first
  command's setpoints, like B2.
- No command needed more than about 143 s to show.

### 3.6 Break test: hunting lost commands (2026-12-20, 16:36-19:01)

A second cloud session (`kumo_break.py`), the reconnect guard turned off, Second Floor in
heat_cool. Each trial: one command, or two 1-20 s apart, or heat then heat_cool with old
setpoints then new setpoints 5 s later (Austin's scheduler pattern). Then a 120 s watch on
the push connection, then a **fresh report forced on a new connection**. If that was wrong:
fresh reports at +3, +6, +10 and +15 minutes, then the command once more and a check 2
minutes later.

- **3 lost in 42 trials** (run 1: 4 trials, stopped by an expired token; run 2: 38 trials):
  - run 1 and run 2 `T4 pair20` (17/25, then 15.5/26.5 C 20 s later): the second command was
    reported at +6/+7 s; **the first command's values came back at +66/+67 s and were still
    there at +12 and +15 minutes.** The same trial, lost twice in a row.
  - run 2 `T5 mode` (heat, then auto with 18/24, then 16.5/25.5 5 s later): 16.5/25.5
    reported at once, **18/24 came back at +80 s and was still there at +15 minutes.**
- **The resend stuck each time:** T4 and T5 were right 2 minutes after one more send, and run
  1's T4 was right after the end-of-run restore, which sent the same values.
- **The push connection missed the stale report in all three losses.** It last showed the
  right values; the stale report (its `updatedAt` 54-67 s old) only arrived when the new
  connection subscribed. Pushes ran late throughout this test, not only in the losses (T2:
  41 s late; T8: 2 minutes late), with this second session open beside Home Assistant's
  own, so the misses may partly come from running two sessions. A check has to read the
  record, not trust the pushed state, either way.
- In the minutes after a command the adapter also reported on a 60 s grid (`updatedAt` at
  :53.8, :55.8, :56.8 ...); T4 and T5 went stale on the second tick after the send.
- All 3 losses fell in the first 45 minutes; trials T6-T38 (17:47-18:59) had none. Room
  temperature and stage (`autoCool`, then `autoHeat` from 18:03) do not explain it.
- One report mixed values: T9 sent 18/24, a report at +67 s showed 18/25 (spCool from
  before). Staleness is per setpoint. **That stale report was the last real one, yet the
  forced report at +120 s showed 18/24**: a record that ends stale does not always mean the
  adapter holds the old values. Only the three losses above were confirmed by forced
  reports; for B2, B10, D2 and E2.5 only the record is known, so "7 of 79" is an upper
  bound for the adapter and an exact count for what the record (and Home Assistant) ended
  showing. A resend fixes either.

### 3.7 Heat mode, and what `realValues` shows (2026-12-20, 20:36-22:15)

A second cloud session (`kumo_heat.py`), the reconnect guard turned off, Second Floor in
heat, spHeat 15.5-19 C (room 20.5-21 C, the unit did not heat). Each trial: one spHeat, two
1-20 s apart, or heat_cool then heat with a setpoint (with or without a second spHeat 5 s
later). Reads once a second for 20 s after the last send, then every 3 s to +180 s, every
Socket.IO event logged, then a forced report; from H12 on also 30 s of reads after it and
`realValues` on every read. Four runs: `heat0` (script error in setup, restored at once),
`heat` (H1-H11), `heat2a` (setup only), `heat2` (H12-H24, then back to heat_cool 15.5/26.5).

| Pattern | Trials | Report with an older spHeat within 180 s | Lost |
|---|---|---|---|
| single | 8 | 0 | 0 |
| pair, gap 1 s | 2 | 0 | 0 |
| pair, gap 5 s | 5 | 0 | 0 |
| pair, gap 10 s | 2 | 0 | 0 |
| pair, gap 20 s | 3 | 0 | 0 |
| heat_cool, then heat + setpoint, then setpoint +5 s | 2 | 0 | 0 |
| heat_cool, then heat + setpoint (one call) | 2 | 0 | 0 |
| **all** | **24** | **0** | **0** |

Plus four setups (heat + setpoint from heat_cool): no stale report either. Home
Assistant's own minute reads matched every trial's target. **Heat behaves like cool.**

- The matching report came 2-9 s after the last send and was right every time; later
  reports (on the adapter's 60 s grid) kept the same value.
- **One exception, outside a watch:** at 21:19:21, 187 s after H11 sent 16 (reported at
  +3.5 s), with nothing pending (`realValues` `{}`), a report showed **spHeat 17.5**, the
  setpoint sent with H9's mode change 9 minutes earlier. It came 5 s after a forced report
  and the end of run `heat`; Home Assistant's poll at 21:19:22 saw it too. Home Assistant
  sent nothing (core log, logbook); a change in the Comfort app cannot be ruled out (no reads
  ran between 21:19:16 and 21:19:27). Run `heat2a` sent 17 six seconds later, so
  whether 17.5 would have stayed is unknown. The same timing (a forced report 180 s after
  the send, then 30 s of reads) in H12-H24 showed nothing like it in 13 tries.
- **`realValues`** (reads once a second, H12-H24): non-empty from the send until the first
  matching report, **2.1-9.1 s after the last send** (median about 5 s), then `{}` to the
  end of each trial. While it was non-empty, `updatedAt` could move with the record still
  holding the command (H18: 19 sent, `realValues {"spHeat": 18}` at +0.1, +2.1 and +4.1 s,
  `{}` at +7.1 s). Back into heat_cool at the end it stayed `{"operationMode": "heat"}`
  until the report at +59 s.
- **In the heat_cool probe of section 3.2 (`kp.jsonl`, every push payload kept), all 18
  stale reports (12 trials and the restore, 8.7-94.8 s after the last send) arrived with
  `realValues` `{}`**: each command had been matched first (`realValues` empty 0.5-8.4 s
  after the send), and the old values came back as an ordinary report afterwards. So
  `realValues` tells when the adapter first took a command; it says nothing about a later revert, and the Comfort app's flashing (which
  stopped at about 7 s in section 3.3) most likely follows it.
- Pushes on the long-lived connection were again unreliable: in run `heat` most adapter
  reports reached it only when the next forced connection subscribed, about 3 minutes late;
  the reads saw them at once.

### 3.8 Overnight lab run: single commands against pairs (2026-12-21, 05:41-12:34 UTC)

`kumo_lab.py run` under `lab_supervisor.py`, three units in heat_cool, a second cloud session
reading each unit once a second around every send, every push kept, a forced report at the
end of each trial (scripts and raw logs: [`evidence/2026-12-21/`](evidence/2026-12-21/README.md)).
Ended with all units restored and verified. Analysed separately by Fable and Copilot from the
raw log (`evidence/2026-12-21/reviews/`); the counts below are the ones both reproduced, or
say whose they are.

- **A single command was never lost: 0 of 167** isolated sends (the previous different send
  156-437 s earlier) ended wrong. But **99 of 167 had a report off target after the first
  match**, all back on target by 101.7 s (Fable; the analysis script scored only 5, so its
  bounce count is not to be used).
- **Two different commands close together were lost 11 of 36 times.** Baseline 18/24, first
  command X = 17/25, then after a gap the final command Y = 15.5/26.5:

  | Gap X to Y | Lost |
  |---|---|
  | 5 s | 1 of 12 |
  | 20 s | 5 of 12 |
  | 65 s | 5 of 12 |
  | about 243 s (control) | 0 of 4 |

  Second Floor and Living & Kitchen only (Primary Bedroom's room, 18.5 C, was too near 18).
- **Every loss ended on X, the first command: 11 of 11.** None on the baseline, none mixed.
  Y was reported first (1.5-7.3 s after it), then X came back 10.2-36.1 s after Y, in 8 of 11
  in two steps: X's heat with the old cool (17/24), then X's cool 5 s later. That is the same
  shape as a command's delayed second application after a single send. Inferred (Fable):
  each command is applied a second time 20-97 s after it is sent; if X's second application
  comes after Y, X wins.
- **What separated losses from successes was what had happened before Y went out**, not any
  field. With X's second application already seen before Y: 0 of 8 lost; without it 11 of 28.
  At the 65 s gap, the old heat still showing (18/25) when Y went out: 5 of 5 lost, otherwise
  0 of 7. A matching report with empty `realValues` before Y did not separate them (true in
  12 of 12 at gaps 20 and 65, with 5 lost in each).
- **No successful pair showed X's full values after Y** (0 of 25 by Fable's count, 0 of 29 by
  Copilot's); all 11 losses did. Two successes showed only X's heat, briefly.
- `realValues` was `{}` at the report that brought X back in 11 of 11.
- No 60 s report tick was found; stale reports fell on a 5 s grid counted from the send
  (Fable).
- **The 2026-12-20 losses fit:** 7 of 7 had a different command 5-60 s before. Six were pair
  losses that ended on the pair's first command; one (D2) was a return to heat_cool.
- **A single command can still be lost after a mode change.** Primary Bedroom: cool, then one
  combined heat_cool 15.5/26.5 command; it ended on 17/25, its cool-mode setpoints.
- The settle check's read 180 s after Y still showed X in 11 of 11 losses, and `settle.py`
  keeps a replaced target as a stale value, so it would have caught all 12 losses of the night.
- **Half-written records:** a read can show a report's new setpoints with the old `updatedAt`;
  the next read about 1 s later shows the new stamp. In this run 266 of 272 such changes
  resolved that way (6 were writes by the Comfort app or something else). The first start of
  the run stopped itself on three of them, taking them for another writer.

### 3.9 Two quick changes in the Comfort app (2026-12-21, 14:04-14:15 UTC)

Second Floor in heat_cool 15.5/26.5 C (60/80 F), the guards off, the record read once a second
and every push kept (`app-20261221T135405Z-app.*`). Jack changed cool from 80 to 78 F in the
app, then about 20 s later to 76 F, and touched nothing for 10 minutes.

| UTC | Record |
|---|---|
| 14:05:25.7 | spCool 26 (79 F) appears, old `updatedAt`, `realValues {"spCool": 26.5}`: the first tap |
| 14:05:27.9 | spCool 25.5 (78 F), 2.2 s later: the second tap |
| 14:05:33.6 | adapter report 25.5, `realValues {}`; the app stopped flashing (Jack: about 6 s) |
| 14:05:43.5 | **adapter report spCool 26, the first tap, 15.6 s after the second**; the app showed 79 |
| 14:05:48.6 | spCool 25 (77 F), then 24.5 (76 F) at 14:05:49.7, 1.2 s later |
| 14:05:53.7 | adapter report 24.5, `realValues {}`; flashing stopped (Jack: about 5 s) |
| **14:06:58.6** | **adapter report spCool 26 again, 68.9 s after the last tap, from the previous burst** |
| 14:07:04.1 | adapter report 24.5; unchanged to the end, forced report 24.5 at 14:15:32 |

- **The app sends every tap as its own command** (only the key changed), one or two seconds
  apart. A change of two degrees is two different commands close together: the pattern that
  loses about 1 in 3 times in section 3.8.
- **The app does nothing about a revert.** It shows the change flashing until `realValues`
  empties at the first matching report (6-8 s), then shows whatever the unit reports. It
  showed Jack the 79. There is no app method to copy.
- The first burst's revert (79) was overwritten by Jack's next change 5 s later, so whether it
  would have stayed is unknown. The second burst ended right; its stale report fixed itself
  in 5.5 s.
- **A revert can bring back a value older than the previous command:** 26 at 14:06:58 was two
  commands back. The settle check keeps replaced targets as stale values, so it covers this.

### 3.10 Holding the second command, and returns from cool (2026-12-21, 14:33-21:04 UTC)

`kumo_lab.py run --phases hold`, all three units, rc 0, everything restored; counts from
`hold-analysis.txt`, checked against the raw log by Fable and Copilot. Setpoints heat/cool in C.
Lost = wrong at the reads 180 or 200 s after the last send.

**Pairs** (Second Floor and Living & Kitchen; a baseline held, X, then Y; half widening the
range, 18/24 to 17/25 to 15.5/26.5, half narrowing it):

| Y sent | Lost | |
|---|---|---|
| 20 s after X (the control) | **3 of 12** | all three widening (3 of 6), all ended on X = 17/25 |
| when a report confirms X (below), else 110-120 s | **0 of 32** | 24 confirmed, 8 at 110 s; median 75 s sooner than 160 s |
| 110 s after X | 0 of 8 | |
| 160 s after X | 0 of 12 | |

- **The release rule** (the lab's `HoldDetector`, ported to `hold.py`): read the unit every 5 s;
  Y may go when a new report dated 15.5 s or more after X's send shows both of X's setpoints with
  `realValues` empty. An earlier match is the echo (the latest was dated 11.3 s after the send,
  the earliest late report 23.0 s). A report with other setpoints cancels a match. Without one,
  Y goes at 110 s, or at 120 s if the newest report is off target. Over every send of both runs
  no off-target report followed a confirming one (0 of 337).
- **What 0 of 32 proves:** the narrowing pairs did not lose in the control either, so the fair
  count is 0 of 16 widening pairs, an upper bound of about 17 % (95 %). The settle check stays.
- **Pushes cannot decide a release:** 200 of 1061 reports were never pushed, 241 more came over
  5 s late.
- 69 of the stale reports in pair trials were **mixed**: heat from one command, cool from
  the other. The adapter applies the two setpoints separately.

**Bursts** (four one-key cool taps at 0, 2.2, 23 and 24.2 s, the app's pattern): with the last
three held and sent as one, 0 lost of 16 (smart), 0 of 8 (160 s), 0 of 4 (110 s); all four sent
unheld, 0 of 3 and one unscored. Nothing was lost either way, so this shows the hold does no
harm to bursts, not that they need it. The rule's verdict was "no switch" on speed alone: 9 of
16 went before 110 s, 10 were required. After every unheld burst the unit went back to the
value from before the whole burst, 35-67 s after the last tap, for 3.5-5.1 s. The unscored trial
is one of these, which the lab took for another writer.

**Returns from cool** (Primary Bedroom: cool 17/25, then one call to heat_cool 15.5/26.5):

| Time in cool | Lost |
|---|---|
| 60 s | 6 of 19 (and one unscored) |
| 300 s | 4 of 20 |

All 10 ended in heat_cool on cool's 17/25. They showed it by 31 s after the return and never
showed the target again; no good return ever showed heat 17. The command sent in cool is
applied after the return, whatever its age.

After all 13 losses of the day the next command, about 207 s after the lost one, held.
`realValues` was empty at all 194 stale reports. 20 462 reads, no 429.

### 3.11 The integration under a break test at Austin (2026-12-21, 23:46 UTC to 02:48 UTC)

The build with the hold and the settle check, driven only through Home Assistant's services
(`evidence/2026-12-21/scripts/ha_break.py`), a second cloud session reading every unit. 87
trials on the three units: **81 right, 2 repaired by the settle check, 4 wrong.**

| Trial | Right | Repaired | Wrong |
|---|---|---|---|
| pairs 5, 20, 45 and 65 s apart | 30 | | |
| slider drags, three-step chains, spam, set and undone | 18 | | |
| return from cool by a `set_hvac_mode` call or the card | 13 | 2 | |
| mode, range with mode, fan or a reload while setpoints wait | 12 | | |
| app changes mode or setpoints while setpoints wait | 6 | | |
| **off while setpoints wait, then `turn_on`** | 1 | | **2** |
| **app sets other setpoints 40 s after Home Assistant's** | 1 | | **2** |

- **Off undone** (Second Floor b0): 17.5/24 sent, off 25 s later with the waiting 16.5/25. The
  unit reported off, then 17.5/24 while off, then 40 s after the off (65 s after 17.5/24) it was
  running in `cool` on 17.5/24. Home Assistant had sent nothing. `turn_on` then kept cool.
- **Setpoints lost in an off** (Living & Kitchen b27): 17.5/24 sent, off 25 s later with the
  waiting 15.5/26.5. While off, the record went back to 17.5/24, and `turn_on` 65 s later copied
  that.
- **App change lost:** the unit went back to Home Assistant's setpoints. Nothing in the record
  says which of the two was meant, so this is left as it is.

### 3.12 Off and mode changes, checked (2026-12-22, 02:55 to 05:41 UTC)

The same test with the off/mode check of section 5, on the cases around it: **69 of 69 ended
right.** Off 15, 30, 50 and 75 s after a heat_cool command, after a pair, twice, from cool, then a
fan command; off with setpoints waiting, then `turn_on`; `turn_on` 10 s after the off; off then
new setpoints; cool or heat after heat_cool.

- **The unit turned itself back on after 2 of 39 offs meant to stay**, in `cool`: Second Floor b16
  (off 15 s after the command) from 50 s to 125 s after it, Primary Bedroom b19 (off 50 s after)
  from 99 s to 125 s. Each was turned off again by the check, 125 s after the heat_cool command,
  and stayed off.
- In 4 more trials a unit that stayed off was back on old setpoints; the check sent off and the
  setpoints again.
- One return to heat_cool from cool (between two trials) was lost and repaired by the settle
  check: 3 real losses repaired in the two runs.
- The setpoints-lost case of section 3.11 did not come back in 6 trials. The losses are random,
  so 0 of 6 is weak evidence; the tests in `test_settle.py` replay it.
- **The cloud refuses a fan command to a unit that is off** with HTTP 400 (3 of 3); Home Assistant
  shows the caller the error, and the off stays.

### 3.13 What Home Assistant shows, and two more kinds of loss (2026-12-22, 15:37 to 20:45 UTC)

Two runs of the build after 1.6.0, which keeps showing what was sent (section 5), again through
Home Assistant's services with a second cloud session reading every unit
([`evidence/2026-12-22/`](evidence/2026-12-22/README.md)). `shown.py` compares the calls with every state
the entities had: 1.6.0 showed something nobody asked for in 113 of the 153 trials of 2026-12-21
it could judge; this build in **3 of 66**, each only when the check gave up after 180 s.

**First run, 66 trials: 57 right, 2 repaired, 7 not as asked.**

| Not as asked | Trials | What happened |
|---|---|---|
| app change 20-40 s after Home Assistant's | 4 of 6 | the known limit of section 3.11 |
| bare heat_cool 25 s after an app change | 2 of 3 | the shown setpoints were sent; 10-24 s later the unit was back on the app's value and stayed |
| `turn_on` 10 s after an off | 1 of 18 | **the cloud dropped it**, below |

- **The dropped command** (Living & Kitchen, 17:47:10.492): the record said `auto`, power 0, with
  `off` in `realValues`, `updatedAt` = the moment of the command, in 30 reads 5 s apart until 17:49:35.8.
  At 17:49:41.0 it said `off` with `realValues` empty and the same `updatedAt`: **the cloud gives up on a
  command the unit has not taken after about 150 s** (145-151 s here, once). No report ever came.
- After an off of 4 minutes an older setpoint never stayed (0 of 9).

**Second run, with both fixed: 39 trials, 38 right, 1 repaired, 0 wrong.**

- The app's value came back once in 6 and stayed; the check sent Home Assistant's again after 180 s
  and that held (Second Floor, 20:40:42).
- `turn_on` 10 s after an off: 12 of 12 right, none dropped, so the repair of a dropped command has
  not been seen live; a test in `test_settle.py` replays the recorded one. Both runs: 1 of 30.
- **An off from the app 1, 5 or 15 s after a `turn_on` stayed off, 9 of 9.** At 5 and 15 s Home
  Assistant showed it after 2-26 s. At 1 s, before the first read of the record, only when the check
  ended, after 180 s (3 of 3): no read ever showed the `turn_on`, so it still counted as on its way.
- Mode changes with no heat_cool command near (cool, off, and cool or off again 10 s later): 12 of
  12 right, none dropped. These had no check in that build; every mode command has one since.

Changes from the reviews came after the second run, from the review of the port to JoeQuantum's integration, and
have run in tests only: a waiting range is kept when the unit falls out of heat_cool by itself; a
failed `off` stops the repeat of the turn-on before it; a repair whose request waits for the rate limit
or a new token is dropped if it is no longer called for, and never shares a request with another call; a mode chosen elsewhere after the unit had already
fallen out of heat_cool is left alone once the 2 minutes are over; every mode command is checked for a
drop (section 5); a push without `updatedAt`, and a record
without setpoints, never lead to a mode being sent again (0 of 2,568 pushes and 0 of 12,210 reads that
day).

### 3.14 A late off after a turn-on, and `dry` (2026-12-25, 16:21 to 23:20 UTC)

The build with every change up to then (log tag `[v13]`; the last two runs on the next one, `[v14]`),
again through Home Assistant's services with a second cloud session reading every unit ([`evidence/2026-12-25/`](evidence/2026-12-25/README.md)). Rooms
at 16.5 to 19 C.

**First run, 51 trials: 39 right, 2 repaired, 10 not as expected.**

| Not as expected | Trials | What happened |
|---|---|---|
| `dry` 110 s after a range | 3 of 3 | the unit left `dry` again, below |
| off, on, and a new range 5 s later | 1 of 9 | the late off, below |
| cool in the app, then a setpoint from Home Assistant | 4 of 9 | the unit stayed in cool; the setpoint was refused, because Home Assistant still showed heat_cool: the app's setpoint was one the unit had in the last 15 minutes (section 5) |
| cool in the app on the same setpoints | 2 of 3 | expected to be overridden; it stayed, and showed |

- **An off from the app 5, 30 or 90 s after a turn-on, then a range from Home Assistant: 9 of 9
  stayed off**, and the range was refused.
- **After a turn-on the unit's next report can still say off.** 28 of 156 turn-ons over the runs of
  2026-12-22 and this day, 0.5 to 4.5 s after the call; the next report, 5 s later (once 10 s),
  said `autoCool` every time. Usually harmless. In Living & Kitchen b12 (18:26 UTC) a range came in
  those 5 s: the cloud refuses setpoints for a unit whose record says off (HTTP 400). 20 s later the
  unit fell back to cool and stayed there: the check on the turn-on had taken the cloud's own copy
  of the command (`auto`, `realValues` empty, `updatedAt` = the moment of the command) for the
  unit's report, and so the off for someone's.

**Second run, only to look at `dry`: it never stayed.** 22 of 22 over both runs, on all three
units, counting one sent again by the check. The unit reported `dry` with `realValues` empty, and
25 to 105 s after the command, in a new report of its own, it was back in the mode it had before: heat_cool, cool, fan only or
off. A second `dry` 130 s after the first was undone as well. Cool and fan only, sent the same way,
stayed (3 of 3 each). So this is not the late second application of a heat_cool command. Likely the
indoor unit refuses `dry` in a room this cold; that is not proven, and nothing was tried in a warm
room.

**Third and fourth run, with the late off fixed: 51 trials, 48 right, 2 repaired, 1 wrong
expectation, 0 wrong.** A range 1, 3, 5 or 8 s after a turn-on (27 trials), a fan change 3 s after
it, an off from the app 2.5 to 5 s after it, and an off from Home Assistant behind a fan change. The
third run stopped early on a mistake in the test script (rc 2, everything restored); the fourth ran to
the end.

- The late off came after 11 of 39 turn-ons. The ranges set then waited and went out when their
  wait was over; none was refused.
- **The failure of the first run came again** (Second Floor b3, 22:05 UTC): the late off, `autoCool`,
  and 20 s later `cool`. The waiting range went out with heat_cool, came back once on older setpoints, was
  sent again, and stayed.
- A fan change was refused twice, sent again 5 s later, and taken.
- Off in the app 2.5 s after a turn-on, then cool in the app on the same setpoints a minute later: the
  unit stayed in cool, every time (7 trials).
- The one not as expected: `turn_on` as the first call after a restart of Home Assistant chose cool,
  as documented, not heat_cool.

### 3.15 Fan changes near a range, waits, and an off nobody saw (2026-12-26, 14:19 UTC on)

Six runs through Home Assistant's services with a second cloud session reading every unit
([`evidence/2026-12-26/`](evidence/2026-12-26/README.md)), on four builds.

**Main test, `[v15]`, 54 trials: 49 right, 4 repaired, 1 not as asked** (a range in the same moment as a
fan change; lost, repaired, lost again, and the trial ended before the second repair). Heat_cool asked
for 33 s after cool was chosen in the app: 9 of 9 right. No entity showed anything nobody asked for.

**Is a setpoint change near a fan change lost? 54 trials with nothing else sent for 130 s before.**

| | Lost, then repaired |
|---|---|
| fan 5, 15 or 30 s before the range | 0 of 30 |
| fan 5 or 25 s after the range | 1 of 15 (25 s) |
| range alone | 0 of 9 |

So a fan change does not disturb the range after it. One after it can: in this loss, and in the one
of the main test, the fan command went out within about 3 s of a short stale report (all of them: end of this section).

**Waits.** A command can wait 10 s after a 429, or for a new token. That never happened in the Austin logs of
2026-12-08 to 25 (about 1,450 commands), so a test build had a service that makes the next command wait. Two runs, 51
trials. The range went out after the wait, was dropped when someone had chosen off or another mode meanwhile, and
the fan change that shared its request still went out. When the unit left heat_cool on the setpoints it
had, as it does by itself, the range took heat_cool along. (The rows `*_same_cool` marked `WRONG` are the test's
mistake: the range was still held, or a read showed the app's cool on its way in `realValues`; keeping cool is right.)

**The bug they found: an off in the app was undone, 2 of 6.** Living & Kitchen, UTC:

| | |
|---|---|
| 19:49:42.550 | off in the app; the record says so at once |
| 19:49:44.739 | the unit reports `cool`, power 1: from before the off, and the record now says that again |
| 19:49:47.9 | a range goes out with heat_cool; nothing showed the off |
| 19:49:49.756 | the unit reports power 0: it did turn off, and does not take heat_cool |
| 19:52:22 | the cloud takes heat_cool back: `off`, `updatedAt` still 19:49:49.756 |
| 19:52:48 | the check takes that for a dropped turn-on, sends it again, and the unit runs |

The recorded drop of section 3.13 was a turn-on to a unit that was off. This unit was on, so the off was
someone's. Since then only an off the unit already had counts as a dropped command (section 5).

**Third run, with that fixed, off 5, 3 and 1 s before the range goes out: 22 trials.** 16 of 17 offs stayed, one of
them after the same hidden off. The other (Second Floor b6): the range went out about 3 s after the
off, which no read or push had shown yet, and the unit took it. It needs a 429, a unit that fell out of
heat_cool, and an off elsewhere within those 10 s. Fixed the next day: section 3.16.

**A running report soon after an off is common:** in the last two of these runs 14 of 69 offs were followed by one
dated 0.1 to 2.5 s after it (`cool` 12 times).

**Main test again, with the fixed code (`[v16]`), 22:46 UTC on, 60 trials:** 56 right, 3 repaired by the check
(a return from cool, two ranges with a fan change 30 s after), 1 marked `WRONG` by a mistake in the test: the app's cool
showed in Home Assistant within 3 s, so the range after it was refused and cool stayed on. Two different calls that both name
heat_cool, close together: 6 of 6. An off in the app: 6 of 6 trials right. The entities showed
one thing nobody asked for, for 0.07 s: the range before, when a waiting one was dropped because the app had turned the unit off.

**A fan change 25 to 36 s after a range, over all three runs of the day with one:** the setpoints were lost in 4 of 24 trials
(`range_fan25` 1 of 6, `fan_range` 3 of 12, `on_fan_range4` 0 of 6); 5 s after, 0 of 9. Three were right after
one resend. The fourth was lost again after the resend, and the trial ended before the next one. **Limit:** the unit then
runs on the older setpoints for 3 minutes, or 6; the entity keeps showing the ones asked for.

### 3.16 The unit is read before a command that waited (2026-12-27, 14:37 UTC on)

The off of Second Floor b6 above was in the cloud's record when the range went out. Nothing had shown it to Home
Assistant. So a request that waited and can turn a unit on now reads the unit right before each try (section 5).

**Forced waits of 10 s (`[v1799]`, 33 trials,
[`evidence/2026-12-27/`](evidence/2026-12-27/README.md)): 33 right.**

| What waited | Off in the app, before the send | Trials | Result |
|---|---|---|---|
| a range that takes heat_cool along | 5, 3 or 1 s | 15 | stayed off |
| cool, asked for in Home Assistant | 3 or 1 s | 9 | stayed off |
| a range, `turn_on` or cool | none | 9 | sent, and taken |

In one of the 24 (Living & Kitchen b7, off 5 s before) a report from before the off hid it from the read too. The range went
out, the unit did not take it, the cloud took its copy back after about 155 s, and the check left the unit off.
**Limit:** the entity showed heat_cool until then.

That build read before every mode that had waited 2 s. The one after it waits for 6 s if a caller named the mode: an off and a
turn-on in Home Assistant within the 5 s gap between two commands would else cancel each other. The forced waits are longer than
both, so the table stands for it too.

**Main test with the final code (`[v17]`, released as 1.7.0, log tag `[v18]`), 16:29 UTC on, 60 trials:** 54 right, 5 repaired by the check, 1 marked `WRONG` by a
mistake in the test. No entity showed anything nobody asked for. An off in the app: 6 of 6 right. Two calls that both
name heat_cool: 6 of 6. The five: two ranges with a fan change 35 s after, a return from cool, a range just before an off and a
`turn_on`, and a held range with two fan changes meanwhile. A seventh resend, between two trials, held too.

**The older value can come back after a resend as well, for a while.** The three ranges with a fan change 35 s after that
were lost (Second Floor b4, Living & Kitchen b7 and b8) were sent again after 3 minutes, went back 10 to 25 s later, and were
right again 85 to 100 s after the resend, with nothing more sent. That is the late second application of section 4. The test
stopped watching Second Floor 25 s before that and called it `WRONG`; the same may be true of the trials of
2026-12-26 that ended "lost again" (section 3.15).

**A fan change 25 to 36 s after a range, both days:** 7 of 33 lost (`range_fan25` 1 of 6, `fan_range` 6 of 18,
`on_fan_range4` 0 of 9).

## 4. Working model

Confidence: **confirmed** = seen directly; **likely** = fits every observation, not proven.

1. Confirmed: the cloud record is a copy that our commands and the adapter's reports both
   write; the last writer wins.
2. Confirmed: a read after a command, until the next adapter report, only echoes the command.
3. Likely: the adapter holds both setpoints and gives the unit one (spHeat in autoHeat,
   spCool in autoCool), as section 2 requires.
4. Confirmed in effect, likely in cause: **the adapter's Auto (dual-setpoint) logic keeps
   its own setpoints, separate from the values a command sets.** Cool and heat modes, where
   that logic is idle, showed no stale report within 180 s (5 and 24 trials); returning to heat_cool brought back setpoints
   from ten minutes earlier.
5. Likely (2026-12-21, section 3.8): the adapter applies each heat_cool command a second
   time, 20-97 s after it is sent, often heat first and cool 5 s later. Between the two a
   report can show an older value, which the second application fixes (99 of 167 single
   commands). If a second, different command is sent before the first one's second
   application, that second application can come after it and win: the unit ends on the
   first command (11 of 36 pairs 5-65 s apart, 0 of 167 single commands). It predicted the hold
   test (section 3.10). Refined there: the late application is the Auto logic's own, so a
   command sent in cool waits for the return to heat_cool and is applied then.
6. Confirmed: a lost command is fixed by sending it again (3 of 3, section 3.6).
7. Ruled out: the Comfort app does not set Auto setpoints some other way, and does not
   guard against a revert. Its changes went stale the same way and it showed the stale
   value (sections 3.3 and 3.9).

Open questions:

- Does a stale report also change what the unit does, or only what is reported? The lost
  cases stay for minutes, so the adapter at least believes it.
- Can a resend be lost again for good? Never seen. The older value comes back for a while (3 of 7 resends in the main test of
  2026-12-27; 85 to 100 s after the resend it was right again, section 3.16).
- Why did losses cluster (3 in the first 45 minutes of the break test, none in the next 33
  trials)? Probably the trial mix: those were pair trials (section 3.8).
- Can a resend go out earlier than 180 s after the send? A read at 60 s already showed the
  final answer in 39 of 39 mode returns, but no resend that early was tried (section 3.10).
- Why does a fan command 25 s behind the setpoints sometimes lose them (7 of 33, section 3.16)? Vane
  commands were never tried. The integration waits again after either.
- Do only pairs that widen the range lose? All 3 daytime losses did
  (widening 8 of 18 at 20 s over both runs, narrowing 0 of 6; one-sided p = 0.06). Overnight
  every pair was a widening one.
- What sets the timing of the stale report (8-99 s)?
- What was the heat report of 17.5 at 21:19:21 (section 3.7): a stale report in heat after
  all, set off by the forced report, or something else? Seen once in 37 forced reports.

- Does `dry` stay in a warm room? Section 3.14 is the only test of it.

## 5. What this means for the integration

Built in the fork (released in 1.6.0), each part reviewed by Copilot and a Claude reviewer
(`evidence/2026-12-21/reviews/`):

- **The hold (`hold.py`): in heat_cool, setpoints that differ from the ones just sent wait**, by
  the rule of section 3.10. Newer setpoints replace waiting ones, and only the last go out.
  - Not held: the same setpoints again; a mode change or off, which goes at once and takes the
    waiting setpoints with it, as one request; a return to heat_cool from another mode (nothing
    to wait for, and waiting did not help); anything outside heat_cool.
  - A fan or vane command goes past waiting setpoints, and the wait starts again after it, once.
  - The caller gets its answer at once; the entity shows the new setpoints. If the cloud then
    refuses them, that is logged as a WARNING and the entity goes back to the report.
  - Only GETs decide, one every 5 s from 20 s after the send and only while something waits (21
    at most). A read that fails ends the reading, and the 110-120 s limit decides. So does an
    unknown cloud clock (taken from the `Date` header of the cloud's answers).
  - `tests/test_hold_replay.py` runs the 64 real pair trials through it: the 32 smart ones end
    for the same reason as in the lab.
  - A mode set in the app or at the unit while something waits ends the wait: the setpoints are
    dropped with a WARNING, not sent into that mode.
  - So does a change in the app meanwhile to a setpoint the waiting calls set (since the release
    after 1.7.0; it used to be overwritten by the ones that waited). A report in heat_cool with
    such a setpoint on a value that is neither one Home Assistant sent or holds, nor one a late
    report can bring back (the unit's setpoints before the send, ones replaced since, those it
    reported in heat_cool in the 15 minutes before the send), nor one the unit had when the
    waiting call was made, drops everything that waits, with a WARNING, and the entity shows the
    report at once. One such setpoint is enough: a range is one request. Decided on every read
    and push as it comes in, the same way before and after the release, so a stale report after
    it does not bring the setpoints back; and also once they are released and out, by the read
    right before the POST: a mode or fan change that took them along goes out without them, with
    the setpoints the unit has then. A setpoint the calls only keep (the other side of a one-sided
    change) drops nothing: it follows the app (below). Not seen live yet. **Limits:** a change in
    the app to a value the unit had in those 15 minutes is not seen, and is overwritten as
    before; an app change Home Assistant never saw, brought back later by a stale report, drops
    what waits too.
  - A waiting call that names heat_cool itself is dropped too, if the unit was turned off or changed after the call
    was made (by the cloud's clock); one made after that goes out.
  - A setpoint a held call only keeps is not taken from a stale report: an older value gives way
    to the one sent; any other value (set in the app) stays, and goes out with the held one. It
    is read again right before the POST, after the read there, from the newest record (since the
    release after 1.7.0; before, the value of the moment the request was built went out). If with
    it the range is not one the unit takes (heat below cool, within the profile's limits, in 0.5
    steps), nothing is sent, with a WARNING.
- **The read 1 s after a send is not a confirmation**, and neither is the first matching
  report: a stale one can follow it. The report right after that read can still be from before
  the command (off, then `cool` for 5 s, then off), in any mode. So the
  entities keep showing a value that reads show only as the cloud's copy (`updatedAt` not newer
  than the moment the cloud took it; or the setting still in `realValues`. An off or a turn-on
  moves `updatedAt` at once; a switch between running modes does not (11 of 11, 2026-12-22), nor
  does a setpoint): until a report shows it, or 30 s
  after the send (`ECHO_FOR`; the latest such flip ended 11.5 s after it). If the last report
  still shows something else then, the unit is read once first, since pushes get lost. This is
  for showing only (`pending.Echo`): what is sent does not use it. The settle check is separate.
- **Settle check, heat_cool setpoints only.** A send with explicit setpoints to a unit in
  heat_cool starts it; 180 s after the last accepted send to the unit (any command), the unit's record is read with a GET (never
  the pushed state, which missed every break-test loss). It is judged only if its
  `updatedAt` is newer than the record's when the send went out (cloud stamps compared with
  each other, no clock comparison), it is a report (`autoHeat` / `autoCool`, and no
  `realValues` for a setpoint) and the mode is still heat_cool:
  - a setpoint on the target: done;
  - on a value a stale report can bring back (the value the unit held when a command overwrote
    it, also one set in the app or for a setpoint the call only kept, a value
    sent in the same check and replaced, setpoints a mode command carried just before, the
    unit's last heat_cool setpoints when it was not in heat_cool, those sent to it in another
    mode before the return): the setpoints are sent
    again, at most twice, with a WARNING; a setpoint set elsewhere is left out (one-key
    commands were tried live in section 3.10);
  - any other value: set elsewhere; that setpoint leaves the check.
  The pair losses ended on the FIRST command of the pair, not on the value before the pair,
  which is why replaced values count.
- **Limit, accepted:** a person who sets a unit back to a value Home Assistant sent or
  replaced in the last minutes looks the same as a lost command and is overridden, at most twice. No field
  separates the two.
- **While a check runs**, the state commands are built from shows the sent setpoints over a
  stale report, so a mode change or `turn_on` within the next minutes does not copy stale
  setpoints into a real command (it did before). **The entity shows what was sent, not the report
  that undid it** (since the release after 1.6.0; setpoints, mode and `off` alike), and goes back
  to the reported state when the check gives up. What is covered is what the check would
  send again, and any other setpoint the unit had in heat_cool in the 15 minutes before the
  command (`RECENT_FOR`): 2026-12-22, a value from 4 minutes and two commands before came back for
  5 s. Such an older one shows, and is not undone, if it is still there when the check reads. Any
  other value was set elsewhere and shows at once. A request that
  was cut off ends the check: older setpoints are then covered for 180 s after the last send, and
  shown if they are still reported.
- **A return to heat_cool is checked with its mode** (`UnitCheck.back`): 2026-12-22, `turn_on` 10 s
  after an `off`, the unit reported `autoCool` at once, `cool` 10 s later, and stayed there. So a
  report of heat_cool proves nothing here either. Read after 180 s like the setpoints; a unit that
  fell back to cool or heat within 120 s of the command, on setpoints it was told before, gets
  heat_cool sent again, once. Later than that it is someone's choice. So is an off, and an off
  after the unit was seen in heat_cool ends this watch: what follows is someone's too. With one
  exception:
- **A mode command the cloud took back is sent again, once** (`UnitCheck.dropped`). 2026-12-22,
  1 of 30 trials of `turn_on` 10 s after an `off`: the record said `auto` with `off` in
  `realValues`, and later `off` with empty `realValues`, `updatedAt` still that of the command. The
  unit never reported and stayed off. A report, or an off or turn-on made elsewhere, moves
  `updatedAt`, so exactly this stamp shows that nobody chose it. An off counts only if the unit was off, or had been
  told to be, when the command went out, and has not reported running since (`UnitCheck.known_off`): else someone's off was
  covered by the cloud's copy (section 3.15). **Limits:** a running report from just before an off clears that too, so a
  turn-on right after it that the cloud drops is not repeated; and a mode asked for here within seconds of an off elsewhere
  that nothing showed yet is not repeated either. The unit then stays off, and shows as off. Replayed in tests, not yet seen live. A switch between running modes
  made elsewhere before the unit's first report does not move it and would be undone once. Every
  mode command is covered. One with no heat_cool command near has a check for this alone
  (`UnitCheck.copy_only`), read after 160 s (`COPY_DELAY`): the cloud keeps the command for about 150 s, and
  an idle unit reports about once a minute (median 55 s over 156 gaps, 2026-12-20 to 22), after which
  the drop can't be told from a change made elsewhere. Whatever else the unit does was someone's
  choice, and shows at once. The copy is taken from reads only, and only until the unit has reported
  the mode: a copy seen later belongs to someone else's command.
- **An off reported within 30 s of a turn-on can be from before it** (section 3.14;
  `UnitCheck.still_off`), until the unit has named a stage (`autoHeat`, `autoCool`). The cloud
  refuses setpoints meanwhile, so they wait, also if they are the ones just sent. If the unit is
  still off after that, someone turned it off: they are dropped, and what the unit does next is
  someone's too, so the turn-on is not sent again. **Limit:** the 30 s rest on those 156 turn-ons,
  where every unit that took the command said so within 14 s; one that took longer would be left as it is. The cloud's own copy of a
  turn-on (`auto`, or an `updatedAt` from the moment of the command) does not count as the unit's
  report, whatever `realValues` says: it is empty in some of them. Outside heat_cool, and for a fan
  or vane change, a request refused with 400 within 15 s of a turn-on is tried again every 5 s
  (`TURNING_ON`), unless a newer mode waits. It names no mode, so it can never turn a unit on.
- **Setpoints for a unit that fell out of heat_cool, or never got it, go with heat_cool.** They
  wait like in heat_cool. Before they go the unit is read once more, and right before the POST
  it is asked again whether the newest record still allows it: an off or another mode from the
  app may not have been seen yet. Then they are refused, as a newer choice stands. Without that
  read a range could turn on a unit that someone had just turned off (found in review, never live).
- **A request that waited reads the unit right before each try** (section 3.16; `wanted` in `_deliver`): one that can turn a
  unit on, every repair, and setpoints the hold released. A wait is a 429, a new token, or the unit's command before it.
  - Every POST goes through that last look (`gate`; the API requires it). A request whose unit left the account while it
    waited, also one that came back under the same serial since, is not sent; nor is anything after shutdown. A POST that
    went out before such a change is taken as the cloud answered, and touches nothing of the unit's afterwards. Nor does
    a read made there for a unit that left meanwhile: what it brings is not kept. The last look checks this before it
    reads as well as after, so it never builds a request, ends a check or stops showing a value for a unit that came back.
    The rate limit counts only requests that went out. Shutdown ends every request's task before it returns, wherever it
    is cancelled (also in the read before heat_cool goes along): one not out yet is refused, one out is cut off, by whether
    a POST passed the last look.
  - The read a second after each request (`_read_back`): every one still running is ended at shutdown, and one started
    for a unit that left the account since (also if it came back under the same serial) is dropped.
  - What a call only keeps (the other side of a one-sided change, the setpoints that go with a mode) is read again there,
    after that read, from the newest record; the request is built again from what the calls set. With such values, a
    request in heat_cool that sets a setpoint must leave a range the unit takes, or it is not sent. A plain switch to
    heat_cool sets none: it goes with the pair the unit has, as it always did, even an inverted one.
  - Setpoints that take heat_cool along: read if they and the last read are over 2 s old (`LOOK_AFTER`). Not sent if the
    record no longer allows it, or if the read fails.
  - Repairs, setpoint-only ones too (since the release after 1.7.0): read if the last read is over 2 s old. Not sent if the
    newest record no longer calls for one: then the check judges the unit at once on that read, with no second read (a
    stale report after it must not bring the repair back), also with a command waiting or out (a fan change made
    meanwhile): what it shows set elsewhere is retired and an end ends the check; only a repair or read still to do
    waits for the commands (a check that has used its last resend ends at once); or if the read fails (the check tries again after 60 s, at
    most twice, as for its own reads). Not sent either if, with the unit's other setpoint as reported, the range is not one
    the unit takes (heat below cool, within the profile's limits, in 0.5 steps): the setpoint left out can have been changed
    elsewhere since the check's read. Then the check ends with a WARNING, and the entity shows the unit.
  - Setpoints the hold released: read if the last read is over 2 s old, unless the hold's own reads failed; not sent if
    a setpoint they set was set elsewhere meanwhile (the hold above). Sent if the read fails: the cap decides, as in the hold.
    An off that took them along is not read for: an off never waits for a read, and only a report already seen keeps them
    out of it.
  - A mode a caller named: read if the call waited over 6 s (`LONG_WAIT`). Not sent if the record says off, dated after the call,
    and the unit was neither off when asked nor told off since. The check then ends, the entity shows off, and the call fails.
    Sent if the read fails.
  - An off from Home Assistant that is queued behind a waiting mode drops that mode, without a read.
  - **Limits:** an off between that read and the send, or hidden by a late report, is not seen. One made just before the
    call and reported after it drops the call. Another running mode chosen elsewhere meanwhile is replaced by the one asked for here.
- **A setpoint from the app that a command overwrote can come back too.** 2026-12-22, 2 of 3
  trials: a bare heat_cool call sent the shown setpoints 24-26 s after an app change, and the
  unit went back to the app's value 10-24 s later and stayed. It is sent again (once needed in 6 later
  trials, and it held). Diagnostics and the DEBUG log keep the raw record.
- **A repair never outranks newer intent:** it is dropped if a caller's command setting a
  mode or setpoint goes out with it or before it, or while a reconnect is being watched, or if
  the unit's newest record shows a mode or setpoint from elsewhere on its way (`realValues`),
  also for a setpoint the repair leaves out.
  A request cut off (timeout, dropped connection) ends the check: what the unit holds is
  then unknown, and nothing is replayed.
- **No second POST after a timeout:** the cloud client re-sent a timed-out command after
  60/120/240 s; it now reports it (and a dropped connection or unreadable answer) as cut
  off, as is a server error (5xx) on a command. A command refused with 429 is tried once
  more after 10 s, then refused (it held the unit's queue up to 7 minutes before); reads
  keep the 60/120/240 s backoff, and no retry starts after shutdown; 401 once after a new
  login.
- **Off and mode check (`settle.py`, `UnitCheck.mode`).** An off or another mode sent within
  120 s of a heat_cool command to that unit is read once, 125 s after that heat_cool command and
  at least 30 s after the mode command. If the unit is running in heat_cool, cool or heat, not
  the mode sent, on the setpoints sent or older ones, or if its setpoints are back on older
  ones, the mode and setpoints are sent again, **once**, and the check ends.
  - Setpoints set meanwhile join the check; they do not cancel an off. A mode or `turn_on` from
    Home Assistant does, and so does a mode from elsewhere that a read shows on its way (the
    record says the new mode, `realValues` still the old one), also after the unit reported the
    mode sent: the check, its repair and what it keeps shown end at once, and the unit's next
    report is someone's choice (since the release after 1.7.0). Only a read started after the
    mode was sent counts, and not when the mode it shows can be the cloud's copy of a mode of
    ours whose request went out, or may have: the mode that POST carried is the one the record
    names. Power 0 alone is no copy of an off: a mode from elsewhere on its way to a unit that is
    off says power 0 too. A repair still at its last look has no copy there,
    so the read it makes there ends the check too.
  - `turn_on` during the check goes back to the remembered mode, else heat_cool, with the
    setpoints that were sent, and those are then checked as usual.
  - **Limits:** the unit can run for a minute or so before it is turned off again. Someone who
    turns it on elsewhere during the check, on the same setpoints, is overridden once.
- Every check ends within 15 minutes of the last caller's setpoints, whatever happens.
- Not built: a check in cool or heat (no stale report seen in either; heat: 24 trials,
  section 3.7), a
  repair of a mode lost more than 2 minutes after a heat_cool command (never seen; the
  reconnect guard covers mode after a reconnect), a
  confirming read after an OK verdict (T9 shows a later read of the record proves little).
- The read after a send does not keep the unit's next command waiting: `off` could wait
  minutes behind one that was backing off.
- Still true for anything that writes past the integration (section 3.8): avoid a second,
  different command to a unit while its previous one is still settling. One
  `set_temperature` with `hvac_mode` is better than a mode call and a setpoint call; the
  scheduler component still splits its calls in two (`custom_components/scheduler/actions.py`
  sends `set_hvac_mode`, waits up to 50 s for the state, then `set_temperature`).

## 6. How these were measured

- **Raw record once a second without cloud requests:** Home Assistant's device diagnostics
  (`GET /api/diagnostics/config_entry/<entry>/device/<device>`) return the coordinator's raw
  record (reads and pushes, before pending commands are applied).
- **Integration log:** at DEBUG, `Sent command to device`, `Raw cloud data ... (before pending
  commands)`, `Device details fetched` and `Applied device_update` (keys only; push values
  are not logged).
- **Scripts and raw logs:** in [`evidence/2026-12-20/`](evidence/2026-12-20/README.md), with
  ids removed: `repro.py` (mode then setpoints), `probe.py` (singles and pairs through Home
  Assistant), `kumo_probe.py` (a second cloud session: 1 s reads, every push event, gaps
  under 5 s), `kumo_break.py` (hunts lost commands and checks them with fresh forced
  reports for 15 minutes).

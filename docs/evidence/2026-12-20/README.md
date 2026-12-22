# Evidence: live cloud tests of 2026-12-20

Raw logs and the scripts that made them, behind the findings in
[`../../cloud-behavior.md`](../../cloud-behavior.md). All tests ran on the Austin units
(Mitsubishi indoor units with Kumo Cloud Wi-Fi adapters), mostly on Second Floor, with
setpoints kept inside a 60-80 F band so the unit did not run. Times in `.log` files are US
Central; `updatedAt` values are UTC (6 hours ahead).

Ids are replaced: serials by unit names (`SECOND_FLOOR`, `LIVING_KITCHEN`,
`PRIMARY_BEDROOM`), and the Kumo user id, record UUIDs, Home Assistant ids, e-mail addresses
and IPs by placeholders. No credentials were ever logged.

## What the logs show

1. **A read right after a command is the cloud's echo.** At +0.08-0.10 s the record holds
   the command with the old `updatedAt` (`kp.log`, lines `read why=right after send`).
2. **Adapter reports move `updatedAt`, stale ones included.** A stale report cannot be told
   from a fresh one by `updatedAt` or by any other field (`kp.jsonl`, every
   `device_update` payload).
3. **In heat_cool, reports 8-99 s after a command often carry setpoints from before it**,
   usually fixed by the next report 5 s later; in cool mode none did (`kp.log`, E1-E5).
4. **Sometimes the stale report is the last one, and the adapter keeps running on the old
   setpoints.** `brk1.log` and `brk.log`, trial `T4 pair20`: 17/25 C, then 15.5/26.5 C 20 s
   later. The second command was reported at +6/+7 s; the first command's values came back
   at +66/+67 s and were still there in fresh forced reports 12-15 minutes later. Reproduced
   twice in a row, and again with Austin's scheduler pattern (`brk.log` `T5 mode`: 18/24 came
   back at +80 s). 3 lost in 42 break-test trials; 7 of 79 heat_cool trials across all tests. The same
   happened at Austin on 2026-12-18 17:30 (wrong for 90 minutes, until the 19:00 schedule set it again, in
   `ha-core-kumo-2026-12-08-to-20.log.gz`) and after a single combined call (`probe.log` D2;
   `kp.log` E3.1 went stale 3 s before its trial ended, so it is not counted).
5. **Sending the command again fixed each loss** (`brk.log` `T4 resend`, `T5 resend`, and
   the restore at the end of `brk1.log`).
6. **The Comfort app is fooled the same way.** Its change went stale at +43 s, after it had
   stopped flashing at +7 s (`app.log`, 16:22).
7. **A push connection can miss a report**: in all three break-test losses the stale report
   was only seen when a new connection forced a fresh report (its `updatedAt` 54-67 s old by
   then).

So a command can only be confirmed by the unit's report well after the last send to it
(about 2-3 minutes), and a lost command has to be sent again.
8. **Heat mode behaves like cool** (`heat.log`, `heat2.log`, 20:40-22:15): 24 trials
   (singles, pairs 1-20 s apart, mode changes into heat carrying a setpoint), no report
   within 180 s of a send carried a spHeat from before it, and no command was lost. One
   report outside a watch did (`heat2a.log`, 21:19:21: spHeat 17.5, 187 s after the last
   send of 16 and 5 s after a forced report, nothing pending); the next run's first command
   replaced it 6 s later, so it is not known whether it would have stayed.
9. **`realValues` marks a command the adapter has not yet matched, and nothing more.** While
   it is non-empty the record holds the command and `realValues` the unit's last reported
   value for each key that differs; it emptied 2-9 s after the last send in all 13 heat
   trials read once a second (`heat2.log`). In the earlier heat_cool probe (`kp.jsonl`)
   **every one of the 18 stale reports arrived with `realValues` already `{}`**: the cloud
   had matched the command and then took the old values as a new report.

## Files

| File | Test | Method |
|---|---|---|
| `logs/repro.log` | 13:01-13:26: mode change then setpoints, 5 trials | through Home Assistant (`scripts/repro.py`) |
| `logs/ha-core-kumo-2026-12-20-1300-1327.log.gz` | the same window, integration side | HA core log, `kumo_cloud` lines, DEBUG |
| `logs/probe.log`, `.jsonl` | 13:44-14:40: singles, pairs, combined calls (A1-D2), 21 trials, 3 lost | through Home Assistant, raw record from device diagnostics once a second (`scripts/probe.py`) |
| `logs/smoke.log`, `.jsonl` | 14:40: second cloud session check | `scripts/kumo_probe.py smoke` |
| `logs/kp.log`, `.jsonl` | 14:41-15:32: E1 singles, E2 pairs at 1-20 s, E3 forced reports, E4 mode then setpoints, E5 cool mode, idle window | own cloud session: send-command direct, reads once a second, every Socket.IO event logged (`scripts/kumo_probe.py`) |
| `logs/app.log`, `.jsonl` | 16:21-16:27: changes made in the Comfort app, three units | listen only, no commands (`kumo_probe.py app listen`) |
| `logs/brk1.log`, `.jsonl` | 16:36-17:01: break test, 4 trials, 1 lost (stopped on an expired token) | `scripts/kumo_break.py`: 120 s watch, then fresh forced reports at +3/6/10/15 min, resend if still wrong |
| `logs/brk.log`, `.jsonl` | 17:02-19:01: break test, second run, 38 trials, 2 lost, both fixed by a resend | same |
| `logs/ha-core-kumo-2026-12-08-to-20.log.gz` | Dec 8-20 Austin integration log, all units | HA core log, `kumo_cloud` lines |
| `scripts/extract_creds.py` | reads the Kumo login from the HA config entry for the second session, to stdin only | |
| `scripts/lag.py` | log analysis of read-after-send lag | |
| `logs/heat0.log`, `.jsonl` | 20:36: first heat run, stopped by a script error in setup (restored at once) | `scripts/kumo_heat.py` |
| `logs/heat.log`, `.jsonl` | 20:40-21:19: heat mode, trials H1-H11, none lost (stopped between trials to add `realValues` to the read log) | own cloud session: reads once a second for 20 s, then every 3 s to +180 s, every Socket.IO event, forced report after each trial (`scripts/kumo_heat.py`) |
| `logs/heat2a.log`, `.jsonl` | 21:19-21:21: setup of the continued run, stopped before any trial; holds the 21:19:21 report of an older spHeat | same |
| `logs/heat2.log`, `.jsonl` | 21:21-22:15: heat mode, trials H12-H24, none lost; also 30 s of reads after each forced report | same, plus `realValues` on every read |
| `logs/heat_summary.txt` | per heat trial: sends, every distinct report, when `realValues` emptied, verdict | `scripts/heat_summary.py` |
| `logs/ha-core-kumo-2026-12-20-2030-2215.log.gz` | the heat test window, integration side (HA's own minute reads match every trial's target) | HA core log, `kumo_cloud` lines |
| `scripts/collect_evidence.py` | copies the logs here with ids replaced (the ids are left out of this copy) | |

A fresh adapter report is forced by opening a new Socket.IO connection and sending what the
Comfort app sends when it opens: `subscribe` (user, then serial), `device_status`,
`force_adapter_request (serial, "iuStatus")`. On an existing connection mid-session,
`force_adapter_request` alone produced nothing.

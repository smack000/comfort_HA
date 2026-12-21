# Fable: review of the implemented hold

Reviewed: `J:\dev\comfort_HA\custom_components\kumo_cloud\hold.py`, the hold code in
`coordinator.py` (lines 863-898, 910-1097, 1194-1378, 1380-1399, 1459-1478), the changes to
`api.py`, `settle.py`, `pending.py`, `diagnostics.py`, and `tests\test_hold.py`. Line numbers are
those of the repo as it stands now. Nothing in the repo was edited; no live contact.

Tests were run on a copy in
`<run folder>\fable-hold-scripts\repo\`:

- baseline on the copy: 512 passed, 1 skipped (same as reported);
- my tests added: `tests\test_fable_break.py` (16), `tests\test_fable_break2.py` (9),
  `tests\test_fable_replay.py` (64, fixture `tests\fable_pairs.json`);
- whole suite with them: 596 passed, 5 failed, 1 skipped. The 5 failures are findings 1-5.

No finding below predates this change; all are in the new code.

## Findings

### 1. Waiting setpoints are sent into another mode when the app changes the mode (medium)

`coordinator.py:1312-1321`. The loop releases what waits as soon as the unit is no longer in
auto. That was added for the restore after a reconnect, which carries `operationMode`. A plain
setpoint command is released the same way.

Sequence (`test_f3_the_app_switching_to_cool_is_not_overwritten_by_what_waited`): X 17/25 at
1.2 s; Y 15.5/26.5 at 11 s, held; the app sets cool at 23 (report at 30 s); at 31.2 s the
integration posts `{spHeat 15.5, spCool 26.5}`. The cool setpoint the user just chose becomes
26.5. Before the hold, Y went out before the app's change and the app's change stayed.

Smallest fix: in that branch, send only when a waiting command sets `operationMode`; otherwise
refuse the waiting commands (`_refuse(..., KumoCloudError("the unit left heat_cool"))`), which
logs the WARNING and puts the entity back on the report.

### 2. An error in `_take_read` during a hold read drops the waiting command (low-medium)

`coordinator.py:1357-1358`. `_take_read` and `_publish` are not guarded in `_hold_read`. An
exception ends the hold task, and its done-callback (`1299-1302`) refuses the waiting commands,
whose callers were told they succeeded. `_settle` guards the same two calls (`566-573`).

Sequence (`test_f2_a_read_that_cannot_be_kept_does_not_drop_the_waiting_command`): `_take_read`
raises once at the first hold read; Y is never sent; only "was not sent" is logged.

Smallest fix: `try/except Exception` around lines 1357-1358, log it, set
`hold.read_failed = True`. The cap then sends Y.

### 3. Fan or vane commands can keep setpoints waiting without end (low-medium)

`coordinator.py:1210-1220`. Each fan/vane command within 120 s of the hold's start makes a new
`Hold` with `sent = now`, with no limit on how often.

- `test_f1_fan_every_minute_does_not_starve_the_waiting_setpoints`: X, Y held, then a fan
  command every 55 s. Y is not sent in 330 s, and would never be. The settle check for X never
  judges either (`_check_busy` sees the waiting command, then "out of time").
- `test_g4_...` (passes, shows the cost): setpoints confirmed at +30 s, fan command at +60 s,
  setpoints at +66 s wait 110 s. Without the fan command they go at once. The hold is fed only
  while a command waits, so the restart cannot know the first setpoints were confirmed.

Smallest fix: one restart per hold. Add `restarted: bool` to `Hold`; in line 1210 treat a hold
with `restarted` like one past `CAP_OFF` (no new hold). Longest wait is then about 230 s.

### 4. After a cut-off return to heat_cool, the next setpoints do not wait (low)

`coordinator.py:1261` and `1312` take the mode from `accepted_state`, which leaves out an
uncertain command. `_cut_off` (`1393`) does start a hold for it, so the two disagree.

Sequence (`test_f13_setpoints_after_a_cut_off_return_to_auto_wait`): unit in cool;
`{operationMode: auto}` times out; setpoints 6 s later are posted at 7.6 s. If the mode command
arrived, this is the scheduler's pattern with no protection.

Smallest fix: one helper for both places: the mode of `accepted_state`, replaced by the
`operationMode` of any pending command with `uncertain` set.

### 5. A local clock set back makes an early report count as confirmation (low)

`hold.py:84-86, 96, 105` with `api.py:234-246`. A report is dated with the median of the last 50
`Date` samples, and compared with wall-clock times taken at the send and at the read. If the
local clock is set back by more than about 4 s (NTP step, VM resume) and fewer than 25 samples
have come since, a report 6-11 s after the send is dated 15.5 s or later and matches. Y then
goes out at about 20 s: the ctl20 case (3 of 12 lost). A clock set forward, or an offset that is
far off, fails safe (no match, the cap decides).

`test_f16_a_local_clock_set_back_makes_an_echo_a_match`: report 6 s after the send, clock back
10 s, old offset: `feed` returns "match".

Smallest fix: in `_note_clock`, clear `_clock_samples` when a sample is more than 2 s from the
median (then `clock_offset` is None for three requests and the cap decides). Sturdier: date a
report by its age at the read (that GET's own `Date` minus `updatedAt`) against the monotonic
time since the send; no wall clock is then involved.

### 6. Known limits to state in README (no code change proposed)

- `test_f12_...`: the app changes a setpoint during the wait (27 at +40 s); the older HA command
  goes out at 120 s and overwrites it. Before the hold the app's change won.
- A read failed once costs the rest of the wait (by design; `hold.py:60`).
- A report read while the cloud clock is unknown, or with `realValues` not empty, still becomes
  `newest` (`hold.py:89`); the same report is "no news" later. Only the first three requests
  after a start are affected.
- Waiting commands are dropped at a restart or unload with a WARNING only.

### 7. Docs behind the code (low)

`CHANGELOG.md:10` and `README.md:22` still say a repair also sends a setpoint "set elsewhere at
the value just read"; the code now leaves foreign keys out (`coordinator.py:604-606`). Neither
file describes the hold yet (`docs\cloud-behavior.md:50-52` does).

## Confirmed

Replay of the hold run (`hold-20261221T143322Z-run.jsonl`):

- `fable-hold-scripts\c2.py`: every send of the day through `Hold.feed` at the integration's
  cadence (first read at 20 s, then every 5 s, records as the lab's GETs returned them). No
  detector release was followed by an off-target report (0 of about 227 detector releases). The 48 smart
  X sends (pairs and bursts) end for the same reason as in the lab, 48 of 48, at -0.5 to +4.5 s
  from the lab's time (median +2.7 s). The only off-target reports after a release are the
  three lost returns (r3, r16, r19) after cap120, where the unit stays on 17/25.
- `tests\test_fable_replay.py`: the 64 pair trials through the coordinator on the virtual clock,
  Y asked 10 s after X: 64 passed. Smart arm: release reason as in the lab, 32 of 32. fixed160 and
  flat110: no off-target report dated after the integration's release, 20 of 20. ctl20: Y not out
  by the lab's 20 s, 12 of 12.
- `test_g1`, `test_g2`: the real lost return r3 (reports as recorded). The repair goes out 180 s
  after the return; a command 30 s after the return waits to 120 s, goes once, and is not
  repeated.

Sequences that hold (all pass):

- Off in the same tick as the cap; Off while a hold read is out, then auto, then new setpoints
  (old task picks up the new hold, one task left).
- Two calls in one tick; the same values asked five times while waiting (one request).
- A fan command in the 5 s gap with setpoints queued behind it; the same with the setpoints'
  caller cancelled (nothing sent, guard put back, no task left).
- A hold read that hangs to its timeout (release at 110-111.5 s); a placeholder record
  (no release); polls every 20 s during the hold; no reads after the release.
- Reconnect in auto with other setpoints (Y at 120 s); disconnected through the cap (Y at 110 s,
  as before the hold); the hold task cancelled (refused with the WARNING).
- heat_cool asked again while setpoints wait: it waits with them, one request.

By reading: a repair cannot be held (the check reads 180 s after the last send; a hold ends at
120 s, and every send that restarts a hold also re-arms the check). No spin in `_run_hold`: each
path awaits or ends. The release is chosen under the lock and decided again in `_send_queued`.
`setpoints()` returns numbers only, so `float()` at `coordinator.py:1222` cannot raise.

Not checked: lint (the WSL venv has no project ruff config), and the real `Date` header path
beyond the tests in `tests\test_api.py`.

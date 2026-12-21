# Fable: cross-review of merged-plan.md

New script: `fable-hold-scripts/b1.py`. Nothing sent, no repo file changed.

## A. The five calls

1. **One-key X, same smart rule: AGREE.**
2. **Success at once for a held caller: AGREE.** `coordinator.py:937` raises "was not sent" for a
   command still queued; a held command must be exempt.
3. **Off or a mode change takes the held setpoints along: AGREE.** It is what goes on the wire
   today when both calls arrive within 5 s.
4. **Fan-only POST past held commands: OBJECT, small.**
   - DATA: no non-setpoint POST was ever tested. 0 of 783 sends in the four 2026-12-21 logs carry
     `fanSpeed` or `airDirection` (hold 381, night2 391, night 10, app 1).
   - Sequence that could lose Y: X at 0 s, fan F at 30 s, X's match at 40 s, Y sent at 41 s. If
     the adapter's late application of F writes the whole state it held at F (X's setpoints), Y
     goes back to X. INFERENCE: the mode returns showed a whole command applied late; nothing
     shows it for a fan command.
   - Smallest fix: send F at once, and restart the mark from F with the same target. Y then waits
     on a match dated 15.5 s after F, or F + 110 s. The settle check covers it either way.
   - Also insert F before the held commands in `pending`: `_clear_shown` stops at the first
     unsent command (`coordinator.py:742`).
5. **First hold read at 20 s: AGREE.** DATA: of 341 heat_cool sends, 50 had an off-target report
   stamped before 20 s. In 49 it was still the newest report at 20 s, so the first read sees it.
   In the other one (PB r19 seed) the report that replaced it was on target at 19.7 s, a match by
   the rule. The 110/120 s decision would differ in 0 of 341.

## B. Copilot's section D

| Copilot's finding | Against the code |
|---|---|
| Send lock held through the refresh | **Real.** `async_send` holds the lock (`:915-920`) while `_send_queued` waits for `_deliver` (`:1038`), which reads the unit (`:1117-1119`) through the 60-240 s backoff (`api.py:258-291`). Merged fix (c) is right. |
| Settle accepts an echo; repair not bound to a newer observation | **Half real.** `judge` takes `operationMode: auto` (an echo) as auto (`settle.py:163`, `reconnect.py:45-48`) and ignores `realValues`. That can only give a false OK, never a false LOST; `realValues` was empty at all 225 end reads. Add to (f): WAIT while `realValues` holds a judged key. The second half is **not real**: nothing awaits between `judge` (`:558`) and the repair's queueing (`:583`), and a repair with the values the unit already holds is harmless |
| Repair sends the foreign key's read value | **Real** (`:578`). Fix (d) is right |
| `_unlearn` leaves a cancelled newer value in the guard | **Real** (`:1164-1169`). With call 2 a held caller has returned and cannot be cancelled, so exposure stays the 5 s it is today. Fix (e) is right |
| `held_before` can lag; `_last_auto` from merged records; `power: 0` | First part **real** (my defects 6 and 7). `_last_auto`: `auto_setpoints` needs power 1 and an auto stage (`settle.py:231`); low. `power: 0`: **not real**, the integration sends off as `operationMode` (`climate.py:517`) and `judge` ends on a reported off |
| Old settle read survives; watchdog late; no shutdown check on a timeout retry | Read: **real, low**; (g) fixes it. Watchdog at `DEADLINE + RETRY_DELAY` (`:475-476`): **deliberate**. Shutdown check: **real, low**: the 429 path checks `closed` (`api.py:292-295`), the timeout path does not (`:262-271`). Add it |

## C. Sequences that break the merged plan

1. **Hold loop against a caller for the lock.** The loop decides to release and waits for the
   lock. A caller gets it first, finds the match, sends held Y with its own Z, and stores a new
   mark. A new W is then held on Z's mark. The loop gets the lock and would send W on the old
   decision. Fix: under the lock, list the held commands again, stop if none, and go back to
   waiting unless the unit's mark is still the one the decision was made on. Choose the owner
   there too, or `:962-968` raises "dropped from the account".
2. **A held command has no window** (`_reschedule_window` counts only sent ones, `:785`). If the
   hold task dies, the command stays queued for good: shown on the entity, the unit busy for the
   settle check (`:491-497`), its keys undecided. Fix: a done-callback on the hold task, like
   `_done` at `:1025-1035`, that refuses whatever is still held, with a WARNING. One hold task per
   unit.
3. **Off while the loop's POST is in flight.** Works: Off waits for the lock and the 5 s gap and
   goes out after Y. No change.
4. **A reconnect watch starts during a hold.** Records are unusable, so the cap releases Y to a
   reconnecting unit; today's code sends then too. The guard already holds Y's values (told at
   `:905-910`), so a restore agrees with Y. Feed the detector the raw record, not the one
   `_take_read` returns with placeholders filled. No other change.
5. **Preserved keys resolved at release: sends a value nobody asked for.** Unit in cool 17/25,
   last heat_cool pair 17.5/24.5. `set_hvac_mode(heat_cool)` goes out with 17/25 carried and
   starts no settle check (`:421-426`). Then `set_temperature(target_temp_low=...)` is held with
   spCool preserved. A report during the hold shows cool 24.5 (the last heat_cool value appeared
   in 22 of 39 returns). At the cap, `:987-988` reads spCool from that report, with no check to
   overlay it, and sends 24.5. Today the gap is 5 s; the hold makes it up to 120 s. Fix: for a
   batch released from a hold, take preserved setpoints from the mark's target.
6. **A poll drops the unit during a hold** (`:1629-1644`). `pending` is popped and the held
   command disappears after its caller was told success. Fix: in that block also drop the mark,
   cancel the hold task and log a WARNING. `async_shutdown` (`:1189-1204`) must cancel hold tasks.

## D. Verdict

**Implement the merged plan with these changes:**

1. Call 4: the fan POST restarts the mark and is inserted before the held commands (A4).
2. Preserved setpoints of a released batch come from the mark's target (C5).
3. The release re-checks the held list and the mark under the lock (C1).
4. Hold task: done-callback, unit-dropped and shutdown clean-up, one per unit (C2, C6).
5. `:937` exempts a held command (A2).
6. `judge` waits on `realValues` for a judged key; the timeout retry checks `closed` (B).

Still no live test needed first. Add to the follow-up requests: a fan-only POST between X and Y,
12 pairs.

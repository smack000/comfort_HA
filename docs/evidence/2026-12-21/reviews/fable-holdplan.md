# Fable: the hold test checked, and the plan to implement

Source: `docs/evidence/2026-12-21/hold-20261221T143322Z-run.jsonl`, re-read from the raw GET, push,
send, `hold_detector` and `trial_end` rows. Scripts and outputs: `fable-hold-scripts/` in this
folder (`load.py`, `a1.py` to `a9.py`, `out-ret.txt`). Nothing was sent, no repo file was changed.
I did not read `copilot-holdplan.txt`.

X = the earlier command, Y = the held one, P = what the unit had before X. A "report" is a
distinct `updatedAt`, with the values of the first record that carried it. Times are seconds after
the send named.

## Short answer

1. The brief's numbers hold. Three of its sentences need correcting (section A).
2. **Implement the smart hold for every setpoint command in heat_cool, with one rule**, as a direct
   port of the lab's `HoldDetector`. Mode changes and power off never wait and take any held
   setpoints with them.
3. **Keep the settle check at 180 s.** The current code does catch the Primary Bedroom mode-return
   loss (trace in section C).
4. **No further live test is needed before implementing.** Three things stay untested and are
   listed under Requests; the settle check covers each of them meanwhile.

## A. The brief's numbers against the raw data

### Confirmed (DATA)

| Claim | Raw data |
|---|---|
| Pairs, smart | 0 lost of 32. 24 released by the detector, 8 by the 110 s cap. 24 of 32 before 110 s (L&K 11 of 16, SF 13 of 16). Saved against 160 s: median 75.4 s, mean 82.7 s; against 110 s: mean 32.7 s |
| Pairs, fixed160 and flat110 | 0 of 12, 0 of 8 |
| Pairs, ctl20 | 3 lost of 12 (L&K h21 17:23:55, SF h24 17:47:07, L&K h33 19:00:49 UTC). Forward 3 of 6, reverse 0 of 6. All three wrong at both reads, on 17/25 |
| Bursts | smart 0 of 16 (9 detector, 7 cap), fixed160 0 of 8, flat110 0 of 4, replay 0 of 3 plus 1 unknown. 9 of 16 before 110 s. Saved: median 70.2 s, mean 81.6 s |
| Mode returns | after 60 s in cool 6 lost of 19 (plus 1 unknown), after 300 s 4 lost of 20. All 10 wrong at both reads, on 17/25, mode autoCool |
| Sends and reads | 381 sends, all 200. 20 462 GETs, none failed, no 429 |

How the three ctl20 losses went, after Y:

| Trial | Y reported | X back | Shape |
|---|---|---|---|
| L&K h21 | +2.7 s | +7.7 s | 17/24, then 17/25 at +12.9 s |
| SF h24 | +1.5 and +6.7 s | +11.5 s | 17/25 directly |
| L&K h33 | +4.3 s | +14.0 s | 17/24, then 17/25 at +18.4 s |

`realValues` was empty at every one of those reports. This is the night2 loss again: X's heat with
P's cool, then X's cool 5 s later.

### Three corrections to the brief

1. **"The first 6 ctl20 trials (morning) lost 0."** True, but 5 of those 6 were reverse trials. The
   forward trials ran at 16:15 (ok), 17:23, 17:47, 19:00 (lost), 20:03 and 20:54 (ok). Direction
   and time of day cannot be told apart in this run.
2. **"Several [mode-return] trials bounced 8 times over 2 minutes first."** The three trials with
   8 off-target reports (r3, r16, r19) are losses, and their reports are one or two steps to 17/25
   and then 17/25 repeated up to 127-138 s. None went back to the target in between. No mode
   return bounced and then recovered late: in the 29 good returns the last off-target report came
   at 41.3 s or earlier.
3. **L&K h44, "5 commands back".** The value was the seed, 15.5/24.5, sent 182 s before the first
   tap. By the analysis script's count that is 4 back. It appeared 35.3 s after the fourth tap and
   was fixed 3.5 s later. **All 4 replay bursts showed the seed after the last tap** (h11 at
   59.3 s, h20 at 62.0 s, h36 at 66.6 s, h44 at 35.3 s), each fixed 3.5-5.1 s later. I agree it is
   a revert and not another writer (INFERENCE: another writer would not put our target back
   3.5 s later with no command).

### New findings (DATA)

- **Mode returns separate cleanly, and early.** All 10 losses showed the full 17/25 between 13.3
  and 31.2 s after the return and never showed the target again. None of the 29 good returns
  showed heat 17 at any time (0 of 29). 7 of the 10 losses came in two steps: 17/24.5, then 17/25.
  24.5 is the cool setpoint the unit last had in heat_cool. 15 of the 29 good returns showed the
  mirror image: 15.5/24.5, then 15.5/26.5.
- **A read 60 s after a mode return already gave the final answer in 39 of 39.** For pairs and
  bursts a read at 105 s or later gave it in 96 of 96; at 90 s one good trial was still off
  target.
- **The release rule never fired wrongly anywhere in the run.** Over every send of the day
  (seeds, X, Y, taps, returns), an on-target report stamped 15 s or more after the send came in
  230 cases, and no off-target report followed it before the next send or within 200 s: 0 of 230.
  With night2 that is 0 of 337.
- **The 15 s line sits in an empty band.** The latest on-target report the detector treated as an
  echo was stamped 11.3 s after X; the earliest it treated as a match was stamped 23.0 s after X
  (76 matches).
- **Y went out 0.1-5.8 s after the matching report's stamp** (median 0.8 s) in the 33 detector
  releases, and at most 0.65 s after the GET that showed it. None lost.
- **All 15 cap releases were silent holds**: no report of any kind after 15 s. The 120 s path
  (off target and unresolved at 110 s) was never taken, and no release was withdrawn. 21 of the 33
  detector releases had an off-target report first.
- **Pushes cannot drive the detector.** 200 of 1061 report stamps were never pushed, and 241 of
  the 861 that were pushed arrived more than 5 s late. Of the 76 matching reports, 11 were never
  pushed and 24 more were pushed over 2 s late.
- **The command after each loss took.** After all 13 losses the next command to the unit, sent
  206-207 s after the lost one, was on target at the last report before the following send: 13 of
  13. In 2 of them (L&K h21, h33) that command had the lost Y's own values, so it was in effect a
  resend at 207 s.
- Mode after a return: never left heat_cool (0 of 40).

Not re-counted: the `realValues` totals (194, 225, 87 of 222). Checked only on the 13 losses,
where it was empty at every report that brought the old values back.

## B. The integration plan

### B1. What is held, and what is not

The hold applies only while the unit's accepted mode is heat_cool.

| Command arriving within the window of the last setpoint send | What happens |
|---|---|
| Setpoints (one or both), different from what was last sent | Held |
| Setpoints equal to what was last sent | Sent now (night2: 60 of 60 repeats harmless) |
| `operationMode: auto` when the unit is already in auto, with or without setpoints | Treated as a setpoint command: held if its setpoints differ |
| Mode change to cool, heat, dry, vent, or off | Sent now. Held setpoints go out in the same request |
| Return to auto from another mode, with or without setpoints | Sent now (no window is open: nothing was sent in auto) |
| Fan or vane only, nothing held | Sent now |
| Fan or vane only, while setpoints are held | Joins the held batch |

Reasons:

- **One rule for one-key and two-key commands.** Home Assistant's `set_temperature` in heat_cool
  always sends both setpoints (`climate.py:574`, the other one is preserved), so nearly every
  held command is the tested two-setpoint case. The burst arm's NO SWITCH verdict failed only
  the "10 of 16 before 110 s" line by one trial; it lost nothing and saved a median 70 s. A second,
  slower path for bursts would cost code and time for no measured gain.
- **Caveat on bursts (DATA):** nothing was lost in a burst with or without a hold (replay 0 of 4
  at the reads, plus the 2 app bursts of section 3.9). So the burst arm shows the hold does no
  harm; it does not show the hold is needed for one-key taps.
- **Mode returns are not held.** 60 s and 300 s in cool lost alike (6 of 19, 4 of 20), so waiting
  does not help. The settle check covers them.
- **Mode then setpoints (the scheduler's pattern) is held like a pair:** the mode command with
  carried setpoints is X, the setpoints are Y. INFERENCE, 0 trials with a hold. After a return the
  rule's signal appeared in 20 of 29 good returns (22-96 s) with no off-target report after it.
- **Fan joins the batch** because the batch stays one request and the queue's order rules stay
  as they are. The cost is a fan change delayed by up to 110 s, only when it overlaps a hold.

### B2. When a window opens (X)

After every request the cloud accepted, in `_deliver` next to `_settle_sent`:

- The unit's accepted mode is now auto, and the request carried `spHeat`, `spCool` or
  `operationMode`: store a mark for the unit.
  - `sent`: loop time, and wall time, when the POST was accepted.
  - `target`: both setpoints from `accepted_state(serial, settled=False)` after the accept. For X
    with one key the other key is the accepted value. For a mode command it is the carried pair.
  - `pre_stamp`: `updatedAt` of the record held when the request went out (`held_before`).
  - a new detector (below).
- The request set another mode or off: drop the mark.
- Fan or vane only: leave the mark alone.
- A request cut off (`_cut_off`): store a mark as if it was sent. The detector may never match;
  the cap releases.

Repairs and reconnect restores are requests like any other: they open a window too.

### B3. The release rule, as the integration runs it

Port `HoldDetector` from `docs/evidence/2026-12-21/scripts/kumo_lab.py:1687-1769` into a new
module `hold.py` with no Home Assistant imports. The shipped rule is then the tested rule.

**Fed by GETs only**, in the order received. For each record:

1. Not a dict, or no `updatedAt`: nothing.
2. `updatedAt` not strictly newer than every stamp seen before (starting from `pre_stamp`):
   nothing. A change of values under an unchanged stamp is ignored.
3. `connected` is not true, `power` is not 1, or `operationMode` is not `autoHeat` / `autoCool`:
   nothing.
4. Stamp dated more than 1 s before the send: nothing.
5. Either setpoint differs from `target` (tolerance `SETPOINT_TOLERANCE`): **off target**. Clears a
   match.
6. `realValues` is a non-empty dict: nothing.
7. The cloud's clock offset is not known, or the stamp is more than 1 s ahead of the read:
   nothing.
8. Stamp dated less than 15.5 s after the send: nothing (the command's echo).
9. Otherwise: **match**. Clears off target.

**Decide**, with `elapsed` = seconds since the send:

- match: release ("detector");
- `elapsed >= 120`: release ("cap120");
- `elapsed >= 110` and not off target: release ("cap110");
- otherwise wait.

**"Dated N s after the send" needs the cloud's clock.** The lab took it from the `Date` header of
every HTTP answer: offset = header time + 0.5 s minus the local time at the middle of the request,
median of the last 50, usable from 3 samples (`kumo_lab.py:441-442`, 371-373). Do the same in
`api.py:_request`. Without an offset the detector never matches and the cap decides. That is why
the threshold is 15.5 s and not 15.

**The hold loop**, one task per unit, started when a batch is first held. It does not hold the
unit's send lock while it waits.

1. Nothing held any more, or shutdown: stop.
2. `decide()` says release: take the send lock, wait for a delivery still out, check that
   something is still held, send the batch. The send stores a new mark; go to 1.
3. Otherwise sleep until the next read: 5 s after the last one, not before 20 s after the send
   (the earliest match was stamped 23.0 s after it), and never past the cap.
4. Read the unit with one GET, no retry, 10 s timeout. Put the record through `_take_read` and
   `_publish` as `async_refresh_device` does, and feed the raw record to the detector.
5. A failed read: no more reads in this hold; the cap releases.

The POST then follows a read by under a second, as in the lab.

### B4. Merging during a hold

Nothing new: the batch is every queued command of the unit, merged oldest to newest, last write
per key (`coordinator.py:961`, 982-984). A held Y replaced by Z was never sent, so it never
reaches the settle check's stale values.

- If the merged setpoints come back to X's values, nothing needs holding: send now.
- A held command with a preserved key takes that key from `accepted_state` when the request is
  built, as today.
- After the release Y is the new X. A command that arrives after that waits on Y's detector.
  INFERENCE: untested as a chain of three; each link is the tested pair, and the rule held at
  every position in the run (0 of 230).

### B5. Callers

**A caller whose command is held gets success at once.** Blocking a service call for up to 110 s
would stall scripts and time out voice assistants. The command shows on the entity at once, as
every queued command does. If the later POST fails, log a WARNING with the unit and the values and
drop the command, as a refused command is dropped today.

One place decides: `_send_queued`, after the rate-limit wait, on the batch it is about to send.

```
hold needed for this batch =
    the unit has a mark, and less than 120 s have passed since it
    and the accepted mode is auto
    and no command in the batch sets operationMode to anything but auto
    and the batch's explicit setpoints (not preserved ones) differ from mark.target
    and mark.detector.decide(elapsed) is None
```

If so: mark each command held, start the hold loop, return. `async_send` returns without error
for a command that is queued and held. A later caller takes the same path, so it waits at most the
5 s gap before it is told. A command that must not wait finds the hold not needed for its batch,
and the batch, held commands included, goes out; the hold loop then finds nothing held and stops.

On unload or shutdown held commands are dropped unsent, with a log line. Nothing is kept across a
restart.

### B6. Read cost and 429 risk

- At most about 21 GETs for one hold (20 s to 120 s at 5 s); about 10 for a typical one.
- Three units holding at once: under 0.6 GET a second for two minutes. The lab ran 0.87 a second
  for 6.5 hours beside Home Assistant's own session with no 429 (0 of 20 462; night2 0 of 21 783).
- `api._request` sleeps 60, 120 and 240 s on a 429 or a timeout of a GET (`api.py:230-231`,
  262-271, 281-291). A hold read must not enter that: give `get_device_details` a single-try
  mode.

## C. The settle check behind the hold

### Is 180 s still right?

**Keep 180 s.** It already counts from the request that actually went out: `_settle_sent` arms it
on every accepted request (`coordinator.py:427`), and a held command makes the unit busy
(`_check_busy`, `coordinator.py:491-497`), so nothing is judged or repaired during a hold.

- DATA for 180 s: every loss was still wrong at 180 s and at 200 s (13 of 13; night2 11 of 11),
  and a command sent 206-207 s after a loss took (13 of 13).
- DATA for something shorter: a read at 105 s or later gave the final answer in 96 of 96 pairs
  and bursts; at 60 s in 39 of 39 mode returns.
- What is missing: a resend sent that early. 0 trials. With the hold in place pair losses should
  be rare, so the gain from a shorter delay is small there. For mode returns it is not small
  (10 of 39 lost, each wrong for 3 minutes), so that is Request 1.

### Does the current code catch the Primary Bedroom loss? Yes.

Sequence: unit in cool reporting 17/25, last heat_cool setpoints 17.5/24.5; one request
`{operationMode: auto, spHeat: 15.5, spCool: 26.5}`; the unit ends on 17/25 in autoCool.

1. `_send_queued` copies the record held as the request goes out, cool 17/25
   (`coordinator.py:981`).
2. `_deliver` accepts the commands, then calls `_settle_sent` (`coordinator.py:1098-1103`).
3. `_settle_sent`: `mode_set` is "auto", so the check is not ended (`:386-392`). The explicit
   setpoints are 15.5/26.5 (`:385`). `accepted_state` now shows auto, so the check goes on
   (`:394-398`). A new `UnitCheck` (`:399-401`). The record before was not auto, so the last auto
   setpoints are passed along (`:405-411`).
4. `UnitCheck.sent` stores stale values for each key: the value before and the last auto value
   (`settle.py:119-124`). Result: spHeat [17, 17.5], spCool [25, 24.5].
5. The timer is armed for 180 s (`coordinator.py:427`).
6. At 180 s `_settle` reads the unit (`:519`) and calls `judge` (`:558`). The stamp is newer than
   the one stored (`settle.py:158-162`); the mode reads as auto (`:163-168`); 17 and 25 are stale
   values (`:177-178`): LOST.
7. `_settle` sends 15.5/26.5 again (`coordinator.py:567-586`); `_settle_sent` counts the resend
   and arms another 180 s (`:417-420`, 427).

The existing test `test_combined_mode_and_setpoints_from_heat` (`tests/test_settle.py:248`) is
this case from heat. DATA from the run that fits each step: the record before the return was
cool 17/25 in 40 of 40; the losses stood in autoCool at 180 s in 10 of 10; the two-step losses
passed through 24.5, which is in the stale list too.

### Do mode returns need an earlier or a repeated read?

- **Repeated: no.** The state at 60 s was the state at 180 s and 200 s in 39 of 39.
- **Earlier: the data supports the read, not yet the resend.** A read at 60 s would have found
  all 10 losses with no false alarm in 29. In 3 of the 10 losses the unit kept reporting 17/25
  until 127-138 s, so something was still running at 60 s. Ship 180 s; add a 60 s read for mode
  returns once Request 1 shows the early resend holds.

## D. Defects in the uncommitted code that the plan must fix

| # | Where | Severity | What is wrong | Fix |
|---|---|---|---|---|
| 1 | `coordinator.py:955-958` (`MIN_SEND_GAP`, `:84`) | High | A second, different setpoint command goes out 5 s after the first. That is the loss: 8 of 18 forward pairs at 20 s over two days, 1 of 12 at 5 s | The hold of section B |
| 2 | `coordinator.py:915-920`, `:1038` | High once the hold exists | `async_send` waits for its request. With a hold the caller would block up to 120 s | Section B5 |
| 3 | `api.py:230-231`, `:262-271`, `:281-291` | Medium | A GET that times out or gets 429 sleeps 60-240 s inside the client. A hold read would stall there | A single-try mode for hold reads; one failure ends the hold's reads |
| 4 | `api.py:_request` | Medium | The cloud's clock offset is not measured, so "stamped 15 s after the send" cannot be computed as tested | Record it from the `Date` header |
| 5 | `coordinator.py:1117-1119` | Low | The read after a send is skipped while any command is queued. A held command would suppress it for the whole hold | Skip only for a queued command that is not held |
| 6 | `coordinator.py:389-398` | Low | Setpoints sent in cool or heat are remembered nowhere. If the return to auto goes out before the record shows them (a queued second call skips the read, and 200 of 1061 reports were never pushed), the stale list lacks them and the loss is judged "set elsewhere" and left | Keep them per unit as `_carried` values in both branches and add them as stale when a check starts |
| 7 | `coordinator.py:413` | Low | Carried setpoints count as stale only for 180 s. The run lost returns onto values sent 300 s before (4 of 20) | Drop the age limit for values sent outside auto, or use `DEADLINE` |
| 8 | `pending.py:19-45`, `diagnostics.py:113`, `:150` | Low | No field for a held command; diagnostics cannot show a hold | `held: bool`; add the mark and detector state to diagnostics |
| 9 | `settle.py:34-36`, `CLAUDE.md`, `docs/cloud-behavior.md` sections 4 and 5 | Low | Comments and rules describe the state before this test (no hold, "may prevent them; it is under test") | Add section 3.10 with this run, rewrite section 5, update `CLAUDE.md` |

Defects 6 and 7 predate this work. Both are small and in files already being changed: fix now.

The brief's three scoring defects in `docs/evidence/2026-12-21/scripts/analyze.py` also predate
this work: pair reverts tagged "not a value of this trial" (`analyze.py:251`), a revert to the
seed called another writer (decided at run time, `kumo_lab.py:1001-1004`, `:1840`), and the "one
night" footer (`analyze.py:290`). Fix now and regenerate `hold-analysis.txt`, since the doc will
cite it; they change no count used above.

`MAX_STALE = 6` is not a defect: see section F.

## E. Unit tests

`tests/test_hold.py`, the detector alone (port the lab's fixture F, `kumo_lab.py:3820-3862`):

1. Echo at 4 s, then a report stamped 30 s on target: match, release "detector".
2. On-target report stamped 14 s: no match. Stamped 15.5 s: match.
3. Off target at 20 s, nothing more: no release at 110 s, release "cap120" at 120 s.
4. Silent: nothing before 110 s, "cap110" at 110 s.
5. Off target, then match: release. Match, then off target: withdrawn, then "cap120".
6. Same stamp with other values: ignored. Stamp not newer than `pre_stamp`: ignored.
7. `realValues` non-empty on target: no match.
8. Not connected, power 0, mode `auto` (an echo) or `cool`: ignored.
9. No clock offset: never a match, the cap decides. Stamp ahead of the read: ignored.
10. One-key X: the target is X's key with the accepted other key; a report with the other key
    off is off target.

`tests/test_send_queue.py` or a new file, through the coordinator with the fake cloud:

11. X, then a different Y 5 s later: one POST; Y is queued and held; the caller of Y has returned;
    the entity shows Y.
12. A matching GET during the hold: Y is posted once, right after it.
13. No report: Y is posted at 110 s. Off target unresolved: at 120 s.
14. Y, then Z during the hold: one POST with Z's values; Y's value never sent and not in the
    check's stale list.
15. Y, then back to X's values during the hold: sent now, no wait.
16. Y equal to X: sent now.
17. Power off during a hold: posted at once with the held setpoints; the hold loop ends; no later
    POST.
18. Mode to cool during a hold: one POST with cool and the held setpoints; the mark is gone; the
    settle check ends.
19. Fan only during a hold: nothing posted until the release; then one POST with both.
20. Fan only with nothing held: posted at once; the mark is unchanged.
21. Mode to auto from cool with setpoints: posted at once; then different setpoints 5 s later are
    held on that request's target.
22. `operationMode: auto` with preserved setpoints while in auto, during a hold: held, one POST at
    the release.
23. A command 121 s after X: posted at once.
24. No hold in cool or heat: two setpoint commands go out 5 s apart.
25. A repair opens a window: a user command 5 s after it is held.
26. The settle timer firing during a hold re-arms and reads nothing; after the release the check
    reads 180 s after Y's POST.
27. A failed hold read: no further reads, release at the cap.
28. The held POST refused: a WARNING, the command dropped, the entity back on the report.
29. Shutdown during a hold: no POST, the loop cancelled.
30. A request cut off, then a different command: held to the cap.
31. A read after a send is not skipped for a held command (defect 5).
32. Setpoints sent in cool, the return queued at once, the unit ends on the cool setpoints: LOST
    and sent again (defects 6 and 7), also with the cool command 300 s before.
33. Reads in a hold: none before 20 s after X, then 5 s apart, one at the cap.

`tests/test_api.py`:

34. The clock offset from `Date` headers: median, unusable under 3 samples, a missing header.
35. The single-try read: one request on a timeout and on a 429, no sleep.

## F. My reading

### Forward-only ctl20 losses, and the morning 0 of 6

- **Not established either way.** Today forward 3 of 6, reverse 0 of 6 (one-sided Fisher
  p = 0.09). With night2's forward pairs at 20 s, forward 8 of 18, reverse 0 of 6 (p = 0.06).
- **The two observations are one.** 5 of the first 6 ctl20 trials were reverse. Take them out and
  "the morning lost nothing" rests on a single forward trial.
- It is not the stage: L&K was in autoHeat and SF in autoCool all day, and both lost.
- I have no mechanism for a direction effect. In the good trials of both directions the later
  two-step report mostly carried P's cool (SF h12, h48, h28), meaning X was never applied; L&K h14
  reverse carried X's cool.
- **What it changes:** if reverse pairs do not lose, the reverse half of the smart arm proves
  nothing. The forward half alone is 0 lost of 16 against 3 of 6 controls the same day
  (p = 0.013), or against 8 of 18 with night2 (p = 0.002). The hold's effect stands; the upper
  bound on its loss rate is about 17 %, not 9 %.

### The deep revert, and `MAX_STALE = 6`

- **6 is enough.** The value that came back was the seed: the value held before the first send of
  the sequence. `UnitCheck` keeps that one whatever the cap does (`settle.py:149-151`).
- Depth seen after the last send: 1 command back in every held arm, the seed in the 4 replay
  bursts. With the hold, each command goes out after the one before it has been applied or 110 s
  have passed, so more than 1 or 2 back is not expected (INFERENCE).
- All 4 deep reverts fixed themselves within 5.1 s; none was there at 180 s.

### Does the second-application model still fit?

**Yes, with one refinement.**

- It predicted the test: a command released on X's late on-target report holds (0 of 33), and by
  110 s the application is over (0 of 15 cap releases, 0 of 12 at flat 110 s), while 20 s still
  loses (3 of 12).
- The replay bursts fit: after four taps in 24 s the adapter's own copy was still the seed, and
  one application then wrote the last tap.
- **Refinement from the mode returns:** the delayed application is the Auto logic's own, and it
  runs only in heat_cool. A setpoint command sent in cool waits, for 300 s as readily as 60 s, and
  is applied after the return. The loss shape says so: 17/24.5 then 17/25 is the cool command's
  pair written over the unit's last heat_cool pair, after Y had been reported. So a mode return is
  a pair whose first command is the last setpoint command of the other mode, whatever its age.
- In each trial exactly one late application showed: X's in a loss, Y's in a success, never both.
  That reads as one pending slot whose values a newer command usually, not always, replaces.
- Not explained: what decides the roughly 1 in 4 to 1 in 2, and the direction effect if it is
  real.

## G. Requests

**None is needed before implementing.** These close what the plan infers, in order of value. All
with the same safety rules as today's run.

1. **Resend after a real loss, and how early.** Primary Bedroom, mode returns as today (auto
   17.5/24.5 for 180 s, cool 17/25 for 60 s, one call auto 15.5/26.5), 48 trials, alternating two
   arms:
   - late: GET at 180 s; if either setpoint is wrong, send 15.5/26.5 again;
   - early: from 45 s, at the first GET with both setpoints on 17/25 under a stamp newer than the
     one before the return, send 15.5/26.5 again at once.
   Score 180 s and 200 s after the resend. In parallel on SF and L&K: 24 forward ctl20 pairs each
   (18/24, 17/25, then 15.5/26.5 at 20 s), with the same late arm, and an early arm that resends
   at the first GET from 105 s showing 17/25. Expected about 12 mode-return losses and about 20
   pair losses. Decides: whether the 180 s resend holds (0 direct trials today), and whether the
   check can move to 60 s for mode returns and about 110 s for the rest.
2. **Mode, then setpoints, with the hold.** Primary Bedroom, 20 trials: auto 17.5/24.5 for 180 s,
   cool 17/25 for 60 s, then `{operationMode: auto, spHeat: 17, spCool: 25}`, then 15.5/26.5
   released by the smart rule on that request (target 17/25). Decides: whether the scheduler's
   pattern is safe behind the hold, and whether sending a return in two steps beats one call
   (10 lost of 39 today).
3. **A chain and a heat-only pair.** SF and L&K, 12 each: X 17/25, Y 16/26 at 20 s by the smart
   rule, Z 15.5/26.5 asked 5 s after Y went out and released by the rule on Y. And 12 each with X
   and Y changing spHeat only (18 to 17 to 15.5, cool held at 26.5).
4. **Direction, small.** 12 more ctl20 pairs per unit, forward and reverse strictly alternating.
   Changes nothing in the plan; it says whether section F's caveat matters.

After the release, the integration's own log is a fifth source: have it log each hold at INFO
(unit, why released, seconds waited) and each repair with its result.

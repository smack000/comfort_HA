# Fable: night2 analysis (run 2026-12-21 05:41-12:34 UTC)

Source: `docs/evidence/2026-12-21/night2-20261221T053151Z-run.jsonl`, re-read from the raw GET, push
and send rows (not from `trial_end` summaries). An adapter report here is a distinct `updatedAt`
with the values of the first record seen carrying it. Scripts and their outputs are in
`fable-night2-scripts/` in this folder (`load.py`, `t4.py`, `t4state.py`, `gaps.py`, `ticks.py`,
`timeline.py`; `out-*.txt`). Nothing was sent and no repo file was changed.

Names used below: **P** = 18/24 (the t4 reset, sent 183 s before the pair), **X** = 17/25 (first
send of the pair), **Y** = 15.5/26.5 (final send). Times are seconds after the X send unless marked
"after Y".

## 1. Headline

1. **Every one of the 11 pair losses ended on X, the first send of the pair, and never on P.** The
   brief's first wording (back to the pre-pair value) was wrong; the corrected brief is right. The
   model "the adapter reverts to its last committed pair" is **refuted**: P was the last pair that
   had fully settled, and 0 of 11 losses ended on it.
2. **What the reports show instead: each command gets a delayed second application, 20-97 s after
   it, and that second application writes the command's own values.** If a newer command arrived
   shortly before it, the older command is put back and stays.
3. **No isolated command was lost: 0 of 167** heat_cool setpoint sends that came at least 156 s
   after the previous different send to the unit (three units). 11 of 36 were lost at gaps 5-65 s.
4. **All 7 losses of 2026-12-20 followed another command within 5-60 s.** None was an isolated
   send. "A single command can be lost too" in `cloud-behavior.md` is not supported any more.
5. Recommendation: **both**. Hold a second, different setpoint command until 120 s after the
   previous send to that unit (keep only the newest), and keep the 180 s settle check with resend
   as the backstop. Details in section 6.

## 2. First-reading claims, checked

| # | Claim | Verdict |
|---|---|---|
| 1 | Single sends never ended wrong; bounces in 5 trials | **End state: confirmed, and stronger.** 0 of 167 isolated sends ended wrong (ab arms S 60, I 30, A 30, plus 39 t4 resets and 4+4 others; gap to the previous send 156-437 s). **Bounce count: wrong.** 99 of 167 isolated sends had at least one report off target after the first match (S 40 of 60, I 21 of 30, A 4 of 30); all 99 were back on target by 101.7 s. `analyze.py` scored 5. |
| 2 | Pairs: 1/12, 5/12, 5/12, 0/4 | **Counts confirmed** from raw reports (gap 5.0, 20.0, 65.0, 243.1 s as sent). Forced read wrong in 11 of 11, and the record still 17/25 at +432 to +493 s in 11 of 11. **Direction corrected:** all 11 ended on X. "No bounce seen in most losses" is a scoring artefact: Y was reported (new stamp) before X came back in 11 of 11. |
| 3 | Mode return lost once, ended on "its last auto pair" | **Loss confirmed (1 of 5 real returns), value description wrong.** Primary Bedroom's last auto pair was 17.5/24.5. It ended on 17/25, the setpoints it held in cool mode just before the return command (spHeat 17 sent 301 s before, spCool 25 sent 150 s before). Reports after the return: 15.5/26.5 at +0.3 and +5.4 s, 17/24.5 at +15.4 s, 17/25 at +20.3 s, still 17/25 at +367 s. |
| 4 | realValues empty at bounces and end GETs | Not re-counted in full. Checked on the losses: `realValues` was `{}` at the report that brought X back in 11 of 11. |
| 5 | Half-written records | Counts confirmed: 272 `unstamped_change`, 266 then labelled `half_written`, 6 `foreign_write`. The raw rows show the values first and the new stamp on the next read (example: living_kitchen 09:08:37.572 GET shows 17/24 under the old stamp, 23 ms after the new stamp 09:08:37.549). |
| 6 | Coverage | Night2 file alone: 21 783 GET, 2172 push, 391 sends, 21 refused sends, 2 socket drops. The brief's 22 086 / 2245 include the short first run. t4 ran on Second Floor and Living/Kitchen only. |

## 3. The pair trials, report by report

Full timelines of all 40 trials: `fable-night2-scripts/out-t4-timelines.txt`. Summary table:
`out-t4-state.txt`.

### 3.1 What a single command looks like (167 isolated sends)

- First matching report 1-7 s after the send. This is the adapter repeating the command.
- **Old heat setpoint reported again** 10.5-31 s after the send, with the new cool setpoint
  (example after P to X: 18/25). Seen after 27 of 137 isolated sends that changed spHeat.
- **Two-step second application**: a report with the new heat and the OLD cool setpoint, then
  about 5 s later both new (example: 17/24, then 17/25). First step seen 19.8-96.6 s after the
  send, in at least 86 of 167. When the old heat came back first, the two-step followed 40-71 s
  after it and fixed the heat.
- Nothing off target after 101.7 s (0 of 99 with a stale report; 95% upper bound about 3%).
- 68 of 167 showed neither. Whether those were applied at once or applied unseen is not known.
- Stale reports sit on a roughly 5 s grid counted from the send (73 of 99 onsets at 0.0-1.9 s
  modulo 5). I found no free-running 60 s tick: the best period fit is weak (Rayleigh R 0.43-0.55
  near 67 s). The t4 "phase" labels therefore mean nothing, as the brief suspected.

### 3.2 The 11 losses

| Unit, trial | Gap | Before Y | X back, s after Y | Shape |
|---|---|---|---|---|
| LK t4.4 | 20 | X reported, nothing else | 10.5 | 17/24, then 17/25 |
| SF t4.9 | 20 | same | 11.7 | 17/25 |
| LK t4.10 | 20 | same | 12.4 | 17/24, then 17/25 |
| SF t4.15 | 20 | same | 15.3 | 17/25 |
| LK t4.15 | 20 | same | 16.2 | 17/24, then 17/25 |
| SF t4.8 | 5 | X reported, realValues not yet empty | 31.0 | 17/24, then 17/25 |
| LK t4.17 | 65 | old heat back (18/25 at +15.8) | 10.2 | 17/24, then 17/25 |
| LK t4.13 | 65 | 18/25 at +16.5 | 11.7 | 17/24, then 17/25 |
| SF t4.12 | 65 | 18/25 at +10.7 | 15.7 | 17/24, then 17/25 |
| LK t4.18 | 65 | 18/25 at +19.4 | 19.1 | 17/24, then 17/25 |
| SF t4.16 | 65 | 18/25 at +14.3 | 19.3 | 17/25 |

In 8 of 11 the return has the exact shape of X's own second application as seen after single
sends: X's heat with P's cool (17/24), then X's cool 5 s later. 24 is the pre-X cool setpoint; Y's
26.5 had already been reported. So the report is not "Y partly undone"; it is X being applied from
P as if Y had not arrived.

### 3.3 What separates losses from successes

State of the reports at the moment Y was sent:

| State when Y was sent | Gap 5 | Gap 20 | Gap 65 | Gap 243 |
|---|---|---|---|---|
| (a) X's two-step second application already seen | - | - | 0 lost of 4 | 0 lost of 4 |
| (b) old heat back on 18, not yet fixed | - | 0 of 3 | **5 of 5** | - |
| (c) neither | 1 of 12 | 5 of 9 | 0 of 3 | - |

- **Data:** with X's second application seen before Y, 0 of 8 lost; without it, 11 of 28
  (hypergeometric p = 0.007).
- **Data:** at gap 65 the split is perfect: old heat showing (18/25) when Y went out, 5 of 5 lost;
  otherwise 0 of 7 (p = 1/792).
- **Data:** "did X get a matching report with empty realValues before Y" does **not** separate:
  it was true in 12 of 12 at gap 20 and 12 of 12 at gap 65, with 5 lost in each. The first match
  is not a commit. At gap 5 it was true in 3 of 12 (0 lost of 3; 1 lost of the other 9).
- **Data:** time since the previous trial's last send (550 or 616 s) and time since the reset
  (183 s in all 32 short-gap trials) do not vary enough to matter; losses occur at both 550 and 616.
- **Data, timing rule:** when a second application showed up after Y, it carried X if it came
  10.2-19.3 s after Y (10 losses) or 31.0 s after Y (1 loss), and carried Y if it came
  25.8-86.2 s after Y (14 of 14 successes; the six that were clearly X's pending application,
  with P's cool as the old value or 18 as the old heat, came 40.8-86.2 s after Y).
- **Inference:** the second application takes its values some 20-40 s before its first visible
  report. A command that arrives inside that window is overwritten when the application
  completes, and nothing applies it afterwards. A command that arrives earlier replaces the
  values in time (this is why gap 5 mostly works: X had not been taken yet), and one that arrives
  after the application is done is safe (state a). At gap 65, state (b) means X's application is
  still to come about 60 s after the heat went back, which lands just after Y: lost every time.
- **Inference, weaker:** the old-heat report shows what the unit really holds. After a loss, the
  next reset's old-heat report showed 17 (X), and after gap-5 successes it showed 18 (P, X never
  applied). So between the first match and the second application the unit is probably still on
  the old setpoint.
- **Unsure:** the 20-40 s window is bounded by few points and one exception-like case (SF t4.8,
  31.0 s). The rule fits all 36 pairs but was found on them, not predicted. I cannot tell a fixed
  latch delay from a variable one.

## 4. How long until a pair is committed

- **Marker:** the two-step second application (new heat with old cool, then both new) is the
  best commit sign in the data: 0 of 8 lost after it. It is not always visible (not seen in 81 of
  167 isolated sends, and 3 gap-65 pairs survived without it), so it cannot be the only rule.
- **Time, from the report pattern:** every stale report after an isolated send ended by 101.7 s
  (99 of 99); the latest second application started at 96.6 s. 2026-12-20 had 99 s; the Austin
  logs have one at 107 s. So: **committed by about 100-110 s**, 95% upper bound about 3% for
  later than 102 s.
- **Time, measured directly:** a different command sent 156-190 s after the previous one was
  never lost: 0 of 124. At 243 s 0 of 4, at 360-437 s 0 of 39. Pooled 0 of 167, 95% upper bound
  1.8%.
- **Gap in the data:** nothing was sent between 66 and 155 s after a previous command. 65 s is
  proven too short (5 of 12). The model predicts some loss up to about 97 s (13 of 167 second
  applications started after 80 s) and none from about 105 s.

## 5. The 2026-12-20 losses

Checked in `probe.log`, `kp.log`, `brk1.log`, `brk.log`:

| Loss | Preceding command | Ended on |
|---|---|---|
| B2 | different pair 5.1 s before | first of the pair |
| B10 | different pair 20.0 s before | first of the pair |
| E2.5 | different pair 20.0 s before | first of the pair |
| T4 (brk1) | different pair 20.0 s before | first of the pair (17/25) |
| T4 (brk) | different pair 20.0 s before | first of the pair (17/25) |
| T5 | heat 45 s before, auto + 18/24 4.8 s before (40 s after the heat command) | 18/24, the first of the pair |
| D2 | heat-mode command 60 s before; itself one combined auto + setpoints call | the setpoints from before it |

- 6 of 7 are the pair loss of section 3 (second command overwritten by the first). D2 is the
  mode-return loss, the same kind as Primary Bedroom's on night2.
- The isolated singles that day (A1-A4, 150 s apart; E1.x, 100 s apart) lost none.
- So 7 of 7 had a command within 60 s before. Night2 agrees: 0 of 167 isolated.
- The "7 of 79, about 1 in 11" rate mixes pairs, mode returns and singles and should not be read
  as a per-command rate.

## 6. What the integration should do

**Both a hold and the settle check.** They cover different losses.

1. **Hold a second setpoint command (coalesce).** When a heat_cool command that changes a
   setpoint is due for a unit less than **120 s** after the last accepted send to that unit, and
   it differs from what was sent, keep it and send it when the 120 s are up. A newer command
   replaces the held one. A command with the same values need not be held (60 of 60 repeats at
   10 s were harmless).
   - Evidence for holding: 11 of 36 lost at 5-65 s, against 0 of 167 at 156 s or more.
   - Evidence for 120 s: all stale reports done by 101.7 s (99 of 99) plus a margin; 107 s in the
     Austin logs. **120 s is inferred, not measured.** The measured safe figure is 156 s. If no
     further test is run, use 160 s.
   - Do not release the hold early on the first matching report or on empty `realValues`: both
     were present before Y in 10 of 11 losses.
   - Sending at once is not a safe alternative: gap 5 still lost 1 of 12 here and B2 on 12-20.
   - The scheduler pattern (mode command carrying old setpoints, new setpoints 5 s later) is this
     case. Best is one combined call; failing that, the setpoints wait out the hold.
2. **Keep the 180 s settle check and resend.** It is the only cover for the mode-return loss,
   which is a single command (1 of 5 on night2, D2 on 12-20), and for anything the hold misses.
   - `settle.py` as written would have flagged all 12 night2 losses: 17 and 25 are values "sent
     and then replaced" (pairs) or "held before the send" (mode return).
   - 180 s is late enough: the record was already wrong and stable at Y + 10-31 s in 11 of 11
     and never recovered by itself.
   - A resend 180 s later is itself an isolated send, the kind that was never lost (0 of 167).
     Night2 did not test resends directly; 12-20 has 3 of 3.
   - With the hold in place, count the 180 s from the send that actually went out.
3. **Doc changes to make** (`cloud-behavior.md`): losses end on the first command of a pair
   (17 of 17 pair losses over both days) or, after a mode return, on the setpoints held just
   before it; isolated commands were not lost (0 of 167); the first matching report is not a
   commit; no 60 s tick was found.

## 7. Trial design and analyze.py

- **Bounce scoring undercounts badly** (5 scored, 99 of 167 isolated sends in the raw reports).
  The watch drops a stamp whose GET and push disagree, and half-written reads make them disagree.
- **Phase cells are empty by design fault:** an idle unit does not report, so three idle stamps
  never exist. The premise of a free-running tick also looks wrong (section 3.1).
- **The settled control is one gap (243 s), 4 trials.** The useful long-gap evidence is the 163
  other isolated sends, which `analyze.py` does not present as such.
- **Every pair used the same three values** in the same order. Whether the loss depends on the
  direction of the change or on which stage (autoHeat throughout) is untested.
- **Arm D (same payload twice)** cannot show this loss: an overwrite by equal values is invisible.
- The mode trials label a one-key match as "old-auto pair seen"; the Primary Bedroom loss was not
  the old auto pair.
- None of this changes the 11 pair losses: each is confirmed by the end GET, the forced read and
  a later record.

## 8. Requests

1. **Close the 66-155 s gap (sets the hold time).** Second Floor and Living/Kitchen, room inside
   19-23 C, heat_cool. Per trial: send 18/24, wait 180 s, send 17/25, then 15.5/26.5 after a gap
   of **80, 100, 120 or 150 s**, in random order, 10 trials per gap per unit (80 pairs). Read at
   1 Hz to +120 s after the last send, GET at +180 s, forced read. Settles: whether 120 s is
   safe. Expected if the model holds: a few losses at 80 s, none from 100 s.
2. **Resend after a real loss.** Same units: 18/24, 180 s, 17/25, 15.5/26.5 at +20 s (loses about
   4 in 10). GET at +180 s; if it shows 17/25, send 15.5/26.5 again and watch 300 s, forced read.
   20 trials per unit. Settles: that the 180 s resend sticks (only 3 of 3 so far).
3. **Mode return.** Primary Bedroom and Second Floor: auto 17.5/24.5, 180 s, cool (or heat) with
   17/25, 300 s, then one combined auto + 15.5/26.5. 10 per unit. Then the same with the return
   split in two: auto with 17/25 first, 15.5/26.5 after 120 s. Settles: the loss rate of a
   combined return (1 of 5 now) and whether a split return with the hold avoids it.
4. **Direction check, small.** 10 pairs at gap 20 with the values reversed (reset 15.5/26.5,
   then 17/25, then 18/24) on one unit. Settles: that the loss is about order, not about these
   values.

## 9. Compared with Copilot

Agreement on: 11 of 11 losses end on X; gap counts; 12-20 losses all followed a command within
about a minute; keep the 180 s check; `settle.py` recognises these losses; bounce undercount.
Where I go further: the separator in section 3.3 (second application seen or not; old heat
showing at gap 65), the 0 of 167 isolated-send figure with the 156 s lower edge, the stale-report
end at 101.7 s, and a concrete hold recommendation. Copilot declines to name a hold time; I name
120 s as inferred and 160 s as measured, and ask for request 1 to decide.

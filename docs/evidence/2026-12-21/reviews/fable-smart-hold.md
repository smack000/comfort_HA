# Fable: answers on the smart-hold proposal

Data: night2 jsonl, re-read. New scripts: `fable-night2-scripts/detector.py` (output
`out-detector.txt`, `out-detector2.txt`). Nothing sent, no repo file changed.
X = the earlier command, Y = the held one, P = what the unit had before X.
"Isolated send" = a heat_cool setpoint send at least 156 s after the previous different send
(167 of them: 107 changed both setpoints, 30 heat only, 30 cool only).

## 1. Do I concur?

**Yes, with a simpler detector and a slightly longer cap.** The first command always goes out at
once; only a second, different command inside the window waits.

Change step 3 to this rule (section 2 has the evidence):

- Release Y at the first adapter report **stamped 15 s or more after X's send that has both
  setpoints on X's values**.
- A report in that period that is off X's values (old heat back, or new heat with old cool) means
  "not yet": keep holding.
- No such report by the cap: release at the cap.
- Keep step 4 (180 s settle check and resend) unchanged.

What Jack would see, from the 167 isolated sends: released by 60 s in 38, by 80 s in 81, by 100 s
in 105, at the cap in the other 60 or so. That is an inference from single sends; pairs released
this way have only been seen 8 times.

## 2. Is the detector well defined?

**The two-step shape as written is not the best rule. "On-target report stamped at least 15 s
after the send" is.**

Data:

- After an isolated send, on-target reports come at 1-10 s (the echo of the command), then none
  until 25 s. Every later on-target report was the end of a second application.
- **Rule B (on target, stamped >= 15 s after the send): fired in 107 of 167, and no stale report
  ever followed it (0 of 107).** Same result with the threshold at 12 or 20 s. At 10 s it breaks
  (2 of 107 had a stale report afterwards), so 15 s is the floor.
- The two-step rule (new heat with old cool, then both new within 12 s): fired in 86 of 167, no
  stale report after it (0 of 86). It misses 21 that rule B catches (heat fixed in one step, or
  the middle report not seen), and its middle report lasts only 4.3-5.5 s, so a 5 s poll can
  miss it. Rule B needs only the last stamp and values, which stay in the record.
- By kind of command (rule B, fired by 100 s): both setpoints 79 of 107; cool only 22 of 30;
  **heat only 4 of 30** (the other 26 showed nothing at all, so the cap decides).
- In the 60 isolated sends where rule B never fired, there was no report of any kind after 15 s
  and nothing was ever stale.
- "Old heat back" was seen after 29 isolated sends, first at 10.5-31.1 s; the unit was on target
  again 30.8-102.4 s after the send in 29 of 29. Releasing on that report would be wrong: it is
  the state of all 5 gap-65 losses.

How often rule B (and the two-step rule, same trials) had fired before Y in the night2 pairs:

| Gap | Fired before Y | Lost among fired | Lost among not fired |
|---|---|---|---|
| 5 s | 0 of 12 | - | 1 of 12 |
| 20 s | 0 of 12 | - | 5 of 12 |
| 65 s | 4 of 12 (at 35.6, 40.8, 60.7, 60.8 s) | 0 of 4 | 5 of 8 |
| 243 s | 4 of 4 (at 30.5-86.9 s) | 0 of 4 | - |

In two of the gap-65 trials Y went out only 4.2 and 4.3 s after the detector would have fired,
and held. That is the whole direct evidence for "send right after it": **0 lost of 8, upper
bound about 31%**. The rule is well defined; its safety for pairs is not yet shown.

Weaknesses to add to the proposal's list:

- The rule is calibrated on X sent to a settled unit. X that itself came soon after another
  command (three commands in a row) is untested.
- The read must be a GET and must compare `updatedAt` with the stamp the record had when X was
  sent; a record with new values under the old stamp (272 seen) is not a report.
- One unit model and firmware on two units for pairs; Primary Bedroom has no pair data.

## 3. Is the cap right?

**100 s is on the edge; use 110 s.** 120 s and 160 s cannot be told apart from 110 s with this
data.

- Latest first step of a second application: 96.6 s. Latest return to target: 101.7 and 102.4 s
  (2 of 107 fired after 100 s). So at exactly 100 s a second application can be in progress.
- With no report at all since 15 s by 100 s, nothing came later either (60 of 60, watched to at
  least 156 s). The cap is for that silent case, and there 100 s looks safe; the 10 s margin is
  for the 5 s poll and the two late ones.
- If an off-target report has been seen and not yet fixed, do not release at the cap; wait for
  the on-target report, up to 120 s, then send anyway and let the settle check cover it.
- Nothing was ever sent 66-155 s after another command, so 100, 110 and 120 s are all inferred.
  The measured safe gap is still 156 s (0 lost of 167).
- The trigger "X less than about 160 s ago" can be "less than the cap ago": once the cap has
  passed, Y goes at once.

## 4. Is the test enough, and what to change?

The three arms are right. Changes:

- **Arm 2 uses rule B** with cap 110 s. Log which path released each trial (detector or cap),
  and the delay.
- **Arm 3 at +110 s**, matching the cap, and add a small arm at +80 s, where the model predicts
  a few losses. Without a losing arm near the cap the night cannot show where the edge is.
- **Add the early-resend arm** (question 5): Y at +20 s; when a report after Y shows X's values
  on both setpoints, send Y again at once.
- Alternate the direction inside every arm (18/24, 17/25, 15.5/26.5 and the reverse order), in
  place of a separate swapped arm.
- Shorten the watch after the last send to 200 s plus the forced read. A trial is then about
  7 minutes (180 s settle, up to 110 s hold, 200 s watch).

One night, Second Floor and Living/Kitchen in parallel, about 60 trials per unit:

| Arm | Per unit | Both units | Decides |
|---|---|---|---|
| 1. Y at +20 s, no repair | 6 | 12 | tonight's loss rate (control) |
| 1b. Y at +20 s, early resend on the signal | 12 | 24 | early resend (about 10 losses expected) |
| 2. smart hold, rule B, cap 110 s | 18 | 36 | the proposal; 0 of 36 gives an upper bound near 8% |
| 3. Y at flat +110 s | 12 | 24 | the cap alone |
| 4. Y at flat +80 s | 8 | 16 | where the edge is |

Primary Bedroom is free meanwhile (its pairs were skipped for room temperature): run the
mode-return repeats there all night, about 35 trials.

Drop if short of time, in this order: gaps 120 and 150 as separate arms (already dropped above),
"X only, no Y" (167 isolated sends answer it), arm 4, then arm 1 (keep 1b).

## 5. Does a successful pair show X's full values 10-31 s after Y and then fix itself?

**No. 0 of 25 successful pairs showed X's values on both setpoints at any time after Y.**

- All 11 losses did: X's heat came back 10.2-31.0 s after Y, with a cool setpoint that was not
  Y's (8 as 17/24 then 17/25 about 5 s later, 3 directly as 17/25), and stayed.
- 2 successes showed **X's heat with Y's cool** (17/26.5) at 10.0 and 10.7 s after Y, and fixed
  themselves 30.5 and 71.3 s later. Both were trials where X's second application had finished
  before Y. So X's heat alone is not the signal; a cool setpoint off Y's value as well is.
- So the signal "after Y, X's heat and a cool setpoint that is not Y's" separated perfectly:
  11 of 11 losses, 0 of 25 successes.
- **Inference:** an early resend on that signal would not have fired wrongly in night2. Wait for
  X's values on both setpoints before resending (the 17/24 step means the application is still
  running).
- **Not known:** whether the early resend sticks. The only resends so far (3 of 3, 2026-12-20)
  came 15 minutes later. Arm 1b tests it. Until then the resend stays at 180 s.
- The Primary Bedroom mode return fits the same signal: the pre-command values were back on
  both setpoints 20.3 s after the return command.

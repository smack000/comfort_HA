# Overnight lab run, 2026-12-21: results to analyse

Run: `kumo_lab.py run` under `lab_supervisor.py`, 05:41-12:34 UTC 2026-12-21, three Austin units
(second_floor, primary_bedroom, living_kitchen), heat_cool unless a mode trial. Ended rc 0: all
units restored and verified, guards back on, failsafe deleted.

Files (repo J:\dev\comfort_HA, folder docs/evidence/2026-12-21/):
- `night2-20261221T053151Z-run.jsonl` (48 MB, every GET/push/send/trial_end, ids redacted)
- `night2-20261221T053151Z-run.log` (human log)
- `night-20261221T045900Z-run.jsonl` / `.log` (first start, stopped after 4 min, see below)
- `night2-analysis.txt` (analyze.py over both runs)
- `scripts/kumo_lab.py`, `scripts/analyze.py`, `scripts/README.md` (trial design: phases ab, t4, modes)
- docs/cloud-behavior.md (findings so far), docs/evidence/2026-12-20/ (earlier runs)

## What the run shows at first reading (check it, do not take it as given)

1. **Single sends never ended wrong.** ab phase, arms A/S/D/I, about 240 trials on 3 units:
   persistent loss 0, end GET wrong 0. Bounces (a stale report that later fixed itself) in
   5 trials, at 12-96 s. On 2026-12-20, 7 of 79 heat_cool trials ended wrong.

2. **Two different sends close together often ended wrong.** t4 phase: unit settled at 18/24
   (baseline, `held` in trial_end), first send 17/25 (`prev`), then after a gap the final send
   15.5/26.5. CORRECTED 2026-12-21 after Copilot's check: the first version of this brief had the
   baseline and first send swapped.
   - gap 5 s: 1 of 12 ended wrong; gap 20 s: 5 of 12; gap 65 s: 5 of 12; settled control
     (long gap): 0 of 4.
   - **Every wrong end was 17/25, the FIRST send**, never the baseline 18/24 and never a mix. The
     adapter went back one command.
   - In most of these losses no bounce was seen before the end: the last report was simply
     17/25.
   - The phase against the adapter's 60 s report tick could not be measured ("fewer than three
     idle reports"), so the phase cells are empty.

3. **Mode return lost once.** primary_bedroom: cool, then heat_cool 15.5/26.5 sent; it ended on
   17/25 (its last auto pair). Old-auto pair 17.5/24.5 reported briefly in 2 return trials.

4. **realValues** was empty at all 19 bounce reports and all 285 end GETs; set at 101 of 277 first
   matching reports. Same as 2026-12-20: it shows the first match, not a later revert.

5. **Half-written records.** First start stopped itself at 23:13 CT: a 1 Hz GET caught a stale
   report's setpoints with the old updatedAt; the next GET showed the new stamp a few ms later.
   kumo_lab.py now labels this `unstamped_change` / `half_written`. Counts are in the jsonl.

6. Coverage: GET 22 086 (0 failed), push 2245, socket drops 2, 21 refused sends on
   primary_bedroom (see the jsonl), t4 on primary_bedroom skipped (room 18.5 too near 18).

## Questions

- Does the data support "the adapter retains or replays the previous command and reports it after
  the final one"? How long must the gap be before it stops (the 65 s gap still lost 5 of 12; the
  settled control, about 243 s, lost 0 of 4)? Can the jsonl narrow it?
- Does this explain the 7/79 single-command losses of 2026-12-20 (were they preceded by another
  command within a few minutes)? The 2026-12-20 logs are in docs/evidence/2026-12-20/.
- What should the integration do: coalesce commands (hold a second command until the first is
  committed), resend after the settle check (custom_components/kumo_cloud/settle.py, 180 s,
  keeps the pre-first-send value as stale), or both? What hold time does the data justify?
- Anything in the trial design or analyze.py that makes these numbers wrong.
- What further live test would settle it. You may ask for one; say exactly what it should send.

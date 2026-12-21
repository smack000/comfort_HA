# Daytime hold test: results, and the revised plan we now need

Run: 2026-12-21 14:33-21:04 UTC (08:33-15:04 CT), Austin, `kumo_lab.py run --phases hold`, rc 0,
all three units restored and checked, guards back on, failsafe deleted. Units: second_floor (SF,
fw 02.08.30), living_kitchen (L&K, fw 02.08.08), primary_bedroom (PB, fw 02.08.30).

Files (in the repo, docs/evidence/2026-12-21/):
- hold-20261221T143322Z-run.jsonl (raw, every GET/push/send/decision) and .log
- hold-analysis.txt (analyze.py output over the run; the numbers below come from it)
- scripts/kumo_lab.py, scripts/analyze.py, scripts/README.md (the hold phase design)
- night2-20261221T053151Z-run.jsonl, night2-analysis.txt (last night, for comparison)
- docs/cloud-behavior.md (findings so far), CLAUDE.md (repo rules)
- Integration: custom_components/kumo_cloud/settle.py, coordinator.py (`_settle_sent`,
  `_settle`, the send queue), pending.py, api.py; tests/test_settle.py. All uncommitted.

## Design (from Fable's smart-hold proposal and Copilot's decision rule)

Pairs (SF and L&K, 16 smart, 6 fixed160, 4 flat110, 6 ctl20 per unit; half forward, half reverse):
baseline held, X sent, then Y (both setpoints each time), Y released by the arm's rule:
- smart: release at the first adapter report (GET, strictly newer stamp) stamped >= 15 s after X's
  send with both setpoints on X's values; an off-target report keeps holding; cap 110 s (120 s if
  an off-target report is still unfixed).
- fixed160 / flat110 / ctl20: Y at +160 / +110 / +20 s.
Bursts (SF and L&K, 8 smart, 4 fixed160, 2 flat110, 2 replay per unit): four one-key spCool taps
at +0/2.2/23/24.2 s, app style. smart/fixed/flat hold taps 2-4 merged into one release;
replay sends all four with no hold.
Mode returns (PB): cool 17/25 for 60 s or 300 s, then one call to auto 15.5/26.5; 20 per dwell.
Loss = any wrong value at the +180 s or +200 s read.

## Results (DATA)

Pairs, verdict ACCEPT (every check passed):
- smart 0 lost of 32 (24 released by the detector, 8 by the cap); 24 of 32 released before
  110 s (L&K 11 of 16, SF 13 of 16); saved median 75.4 s, mean 82.7 s against fixed160 and a
  mean 32.7 s against flat110.
- fixed160 0 of 12, flat110 0 of 8.
- ctl20 (Y at +20 s) 3 lost of 12: L&K 2 of 6, SF 1 of 6. All three forward (3 of 6 forward,
  0 of 6 reverse) and all ended on X = 17/25 (one command back). The first 6 ctl20 trials
  (morning) lost 0; the losses were at 17:23, 17:47 and 19:00 UTC. Last night ctl20 lost 5 of 12.
- 0 of 32 leaves a 95 % upper bound of about 9 %.

Bursts, verdict NO SWITCH: smart 0 lost of 16, fixed160 0 of 8, flat110 0 of 4, replay 0 of 3
(+1 unknown, see below). Only the time rule failed: 9 of 16 released before 110 s (needed 10).
Saved median 70.2 s, mean 81.6 s against fixed160.

Mode returns (PB), cool -> auto in one call:
- after 60 s in cool: 6 lost of 19 (+1 unknown)
- after 300 s in cool: 4 lost of 20
- every wrong read ended on cool's 17/25; several trials bounced 8 times over 2 minutes first.
  The dwell made no visible difference, so a hold before the return would not help.

Reverts: stale reports during and after holds in every arm, all fixed by the +180 s read except
the losses above. In replay bursts the unit showed values 2 and 4 commands back.

One "unknown" (L&K h44 burst-replay rev, 20:24:56 UTC): 35 s after the fourth tap the unit
reported spCool 24.5, the seed value held before the whole burst (5 commands back); the scorer
called it another writer. The +180/+200 reads were correct. We believe it is a deep revert,
not another writer.

realValues: empty at all 194 stale reports and at all 225 end reads; set at 87 of 222 first
matching reports. Pushes: 390 of 1554 emitted more than 5 s after their updatedAt.

Known scoring defects in analyze.py (not fixed yet): pair reverts are all tagged "not a value of
this trial" (burst reverts are tagged correctly); a revert to the pre-trial seed is called a
foreign write; the footer says "one night" for a daytime run.

Firmware: both firmware versions lost at similar rates last night (L&K 6 of 18, SF 5 of 18).
Network: each adapter holds one outbound TLS connection to port 8883 (MQTT-style) on AWS
us-west-2; local API credentials (cryptoSerial) are not served to this account, so the adapter
cannot be read locally.

## The integration today (uncommitted)

- Send queue: one in-flight batch per unit; pending commands for a unit merge (newest values win)
  while a batch is out.
- settle.py: after an accepted command with explicit setpoints in heat_cool (auto), a GET at
  CHECK_DELAY = 180 s after the last send; a setpoint back on a stale value (held before the
  first send, a replaced target, or the setpoints of the last auto report when the unit was not in
  auto) is LOST and resent, at most MAX_RESENDS = 2; any other value is another controller's and
  leaves the check. A new user send restarts the clock. A mode set to something other than auto
  ends the check.
- There is no hold: a second command goes out as soon as the first batch's HTTP call returns.

## What Jack asked for

"Once the testing is over, have Fable and Copilot collaborate on revising the plan to be whatever
we need to do, and then implement it in our version." Work it around the cloud the way the app
probably would; the app itself does nothing about reverts (cloud-behavior.md 3.9).

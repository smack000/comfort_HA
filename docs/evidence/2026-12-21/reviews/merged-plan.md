# Merged plan v1 (Claude), from fable-holdplan.md and copilot-holdplan.txt

Base: fable-holdplan.md sections B to E, with the changes below. Anything not mentioned here is as
Fable wrote it.

## Agreed by both, not reopened

- Smart hold after an Auto setpoint command; cap 110 s, 120 s if off target and unresolved.
- Mode returns (cool/heat to auto) are not held; the settle check covers them.
- One settle read 180 s after the last request that went out; MAX_STALE = 6.
- Hold reads: GET only, about every 5 s, single try; a failure or 429 stops them and the cap
  decides. Pushes never release.
- No live test needed before implementing.

## Where you differed, and my call

1. **One-key X.** Copilot: flat 110 s. Fable: same smart rule. CALL: same smart rule. In heat_cool
   `climate.py:573-578` always preserves the side not given, and `_send_queued` adds it to the
   request (`coordinator.py:986-998`), so the wire command always has both setpoints: the tested
   pair. The burst arm (one key on the wire) lost 0 of 16 and missed only the speed line.
2. **Callers of a held command.** Copilot: report only once accepted. Fable: success at once.
   CALL: success at once; a later failure is a WARNING and the entity goes back to the report. A
   service call blocked for 110 s stalls scripts and voice assistants.
3. **Off, or a mode change to cool/heat/dry/vent, during a hold.** Copilot: drop the held Auto
   setpoints. Fable: goes out at once with them in the same request. CALL: Fable. Without a hold
   those setpoints would already have been sent, and dropping them loses what the user asked for
   when the unit returns to auto. Explicit values in the new call win per key, as today.
4. **Fan or vane only during a hold.** Copilot: its own POST now. Fable: joins the held batch.
   CALL: Copilot. A fan change that takes up to 110 s looks broken, and the keys are disjoint. It
   does not touch the mark, the detector or the held commands.
5. **First hold read.** Fable: 20 s after X. Copilot: promptly. CALL: 20 s; nothing before it can
   release, and an earlier off-target report is followed by later ones or by the 110 s cap.
   Challenge this if an off-target report seen only before 20 s would matter to the 120 s cap.

## Defects, checked against the code

| # | From | Checked | Action |
|---|---|---|---|
| a | Fable 1-5, 7, 8 | real, or needed by the hold | fix as Fable says |
| b | Fable 6 (setpoints sent in cool remembered nowhere) and 7 (`coordinator.py:413` age limit) | real | fix as Fable says |
| c | Copilot: the send lock is held through the refresh after a send (`_send_queued` waits for `_deliver`, which sleeps 1 s and then reads; a 429 or timeout on that GET backs off 60-240 s) so Off can wait minutes | real | end the delivery when the POST is decided; do the refresh in its own task |
| d | Copilot: a repair re-sends the foreign key's value as just read (`coordinator.py:578`) | real but deliberate; one-key commands are now tested live, so the reason for it is gone | omit foreign keys; change `test_repair_leaves_a_key_set_elsewhere_alone` |
| e | Copilot: `_unlearn` leaves a cancelled newer command's value in the reconnect guard when an older queued command sets the same key (`coordinator.py:1152-1172`) | real | recompute each affected key: newest surviving unsent command's value, else what the unit holds |
| f | Copilot: `judge` accepts a report that is not an Auto stage or is not connected | low: a LOST verdict needs a stale value, which our own echo never shows | require power 1 and autoHeat/autoCool, else WAIT |
| g | Copilot: a superseded settle read keeps running through its backoff; the watchdog runs past the stated deadline | low | settle reads use the single-try mode; leave the watchdog |
| h | Three lab scorer defects | real | fix and regenerate hold-analysis.txt |

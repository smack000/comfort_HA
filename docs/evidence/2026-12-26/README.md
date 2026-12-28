# Evidence: fan changes, waits, and an off nobody saw, 2026-12-26

Logs behind section 3.15 of [`../../cloud-behavior.md`](../../cloud-behavior.md), tested through Home Assistant's
services on the three Austin units, with a second cloud session reading every unit every 5 s. Setpoints
60-64 F heat and 75-80 F cool, at least 1 C from the room; rooms at 16.5-20 C.

Ids are replaced: serials by unit names, account, site, device, entry and automation ids by
placeholders. Unpack the `.gz` files with `gunzip -k`. Times are UTC in the run logs and US Central in
the Home Assistant log (UTC-6).

| File | What |
|---|---|
| `final-20261226T141914Z-run.*` | main test, `[v15]`, 54 trials: 49 right, 4 repaired, 1 not as asked; rc 0 |
| `fan-20261226T161556Z-run.*` | a fan change before and after a range, `[v15]`, 54 trials: 53 right, 1 repaired; rc 0 |
| `wait-20261226T173442Z-run.*` | requests that wait, test build `[v1599]`, 33 trials: 27 as expected; the 6 `WRONG` rows are the test's mistake; rc 0 |
| `wait2-*-run.*` | the same with other timing, 18 trials: 12 as expected, 4 the test's mistake, **2 units turned on again after an off in the app**; rc 0 |
| `wait3-*-run.*` | the off 5, 3 and 1 s before the range goes out, test build `[v1699]` with the fix, 22 trials: 19 as expected, 2 the test's mistake, 1 unit turned on (the known limit); stopped by hand, rc 2, everything restored |
| `final2-*-run.*` | the main test again with the fixed code, `[v16]`, 60 trials: 56 right, 3 repaired, 1 `WRONG` row that is the test's mistake (Primary Bedroom b4); rc 0 |
| `*-shown.txt` | `shown.py` (in [`../2026-12-22/scripts/`](../2026-12-22/README.md)) over each run: every time an entity showed something nobody asked for. Not jumps, though listed: `restore` rows (the next run had begun), and in the `wait` runs a range that was shown while it waited and whose call then failed |
| `ha/ha-core-kumo.log.gz` | the integration's DEBUG log during all of them |
| `scripts/ha_break.py` | the test, all plans of the day; needs `kumo_lab.py` from [`../2026-12-21/scripts/`](../2026-12-21/scripts/README.md) |
| `scripts/wait-build.patch` | what the test builds had on top: the service that makes the next command wait |

## Where to look

- **An off in the app undone:** `wait2`, Living & Kitchen b1, 19:49:42 to 19:52:54 UTC; the resend is in the log at
  13:52:48 US Central. Again in Primary Bedroom b5, 20:41:45 to 20:44:57 UTC.
- **The same hidden off, with the fix:** `wait3`, Second Floor b0, 21:16:47 UTC. The unit stays off.
- **The limit:** `wait3`, Second Floor b6, 22:15:55 UTC.
- **A range lost to a fan change after it:** `fan`, the one trial marked `repaired` (`range_fan25`); `final2`, Primary
  Bedroom b9 and Second Floor b17.

After each run the units were back on heat_cool 15.5/26.5 C (60/80 F) in a fresh report, both vacation
automations were on again and the temporary failsafe automation was deleted, each read back.

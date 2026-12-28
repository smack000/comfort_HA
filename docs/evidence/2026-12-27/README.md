# Evidence: the unit is read before a command that waited, 2026-12-27

Logs behind section 3.16 of [`../../cloud-behavior.md`](../../cloud-behavior.md), tested through Home Assistant's
services on the three Austin units, with a second cloud session reading every unit every 5 s. Setpoints
60-64 F heat and 75-80 F cool, at least 1 C from the room; rooms at 17-19 C.

Ids are replaced: serials by unit names, account, site, device, entry and automation ids by
placeholders. Unpack the `.gz` files with `gunzip -k`. Times are UTC in the run logs and US Central in
the Home Assistant log (UTC-6).

| File | What |
|---|---|
| `wait4-20261227T143721Z-run.*` | requests that wait 10 s, with an off in the app 5, 3 or 1 s before they go out; test build `[v1799]`, 33 trials: 33 right; rc 0 |
| `final3-20261227T162920Z-run.*` | the main test with the final code, `[v17]`, 60 trials: 54 right, 5 repaired, 1 `WRONG` row that is the test's mistake (Second Floor b4); rc 0 |
| `*-shown.txt` | `shown.py` (in [`../2026-12-22/scripts/`](../2026-12-22/README.md)) over each run: every time an entity showed something nobody asked for. Not jumps, though listed for `wait4`: `restore` rows, and the `wait4_mode_off*` rows, where the test's own next call was shown for 5-7 s while it waited and was then refused |
| `ha/ha-core-kumo.log.gz` | the integration's DEBUG log during both |
| `scripts/ha_break.py` | the test, with the `wait4` plan (run as `--plan wait4` and `--plan final2`); needs `kumo_lab.py` from [`../2026-12-21/scripts/`](../2026-12-21/scripts/README.md) |
| `scripts/wait-build.patch` | what the test build had on top: the service that makes the next command wait |

## Where to look

- **An off a late report hid from the read too:** `wait4`, Living & Kitchen b7 (`wait3_off5`). The range goes out, the unit
  stays off, and the entity shows heat_cool until the cloud takes its copy back, about 155 s later.
- **The older value back after a resend, then right by itself:** `final3`, Second Floor b4: resend 17:03:01 UTC, older cool
  setpoint 17:03:26, right again 17:04:41.114. The test ended the trial at 17:04:16; its next call was sent at 17:04:41.6.
  Also Living & Kitchen b7 and b8.

After each run the units were back on heat_cool 15.5/26.5 C (60/80 F) in a fresh report, both vacation
automations were on again and the temporary failsafe automation was deleted, each read back.

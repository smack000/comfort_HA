# Evidence: turning a unit on, and dry, 2026-12-25

Logs behind section 3.14 of [`../../cloud-behavior.md`](../../cloud-behavior.md): two builds after 1.6.0
(log tags `[v13]` and `[v14]`; the second fixes what the first run found), tested through Home
Assistant's services on the three Austin units, with a second cloud session reading every unit every
5 s. Setpoints 60-64 F heat and 75-80 F cool, at least 1 C from the room; rooms at 16.5-19 C.

Ids are replaced: serials by unit names, account, site, device, entry and automation ids by
placeholders. Unpack the `.gz` files with `gunzip -k`. Times are UTC in the run logs and US Central in
the Home Assistant log (UTC-6).

| File | What |
|---|---|
| `checked-20261225T162101Z-run.*` | first run, `[v13]`, 16:21-19:35 UTC, 51 trials: 39 right, 2 repaired, 10 not as expected; rc 0 |
| `dry-20261225T193910Z-run.*` | second run, `[v13]`, 19:39-21:05 UTC: `dry` from heat_cool, off and fan only, once and twice, with cool and fan only to compare; rc 0. Its `WRONG` rows are the `dry` ones |
| `turnon-20261225T210801Z-run.*` | third run, `[v14]`, 21:08-21:38 UTC, 9 trials; stopped by a mistake in the test script (`ValueError`), rc 2, everything restored |
| `turnon2-20261225T213824Z-run.*` | fourth run, `[v14]`, 21:38-23:17 UTC, 42 trials: 41 right, 1 repaired; rc 0 |
| `*-shown.txt` | `shown.py` (in [`../2026-12-22/scripts/`](../2026-12-22/README.md)) over each run: every time an entity showed something nobody asked for |
| `ha/ha-core-kumo.log.gz` | the integration's DEBUG log during all four |
| `scripts/ha_break.py` | the test, plans `checked`, `dry` and `turnon`; needs `kumo_lab.py` from [`../2026-12-21/scripts/`](../2026-12-21/scripts/README.md) |
| `scripts/on_off.py` | lists the modes a unit reported after every turn-on, with the seconds since the call |

## Where to look

- **A range refused after a late off, and the unit left in cool:** first run, Living & Kitchen b12
  `off_on_range`, 18:25:41 UTC.
- **The same again, put right:** fourth run, Second Floor b3 `on_range5`, resend at 16:13:00 US Central.
- **A fan change refused and tried again:** log 15:29:32 and 16:31:24 US Central.
- **Off in the app right after a turn-on, a waiting range dropped:** fourth run, Second Floor b1, log
  15:51:36 US Central. For a moment (0.1 s) the older range showed before the off did.

After each run the units were back on heat_cool 15.5/26.5 C (60/80 F) in a fresh report, both vacation
automations were on again and the temporary failsafe automation was deleted, each read back.

# Evidence: what Home Assistant shows while a command is being checked, 2026-12-22

Logs behind section 3.13 of [`../../cloud-behavior.md`](../../cloud-behavior.md): two builds after
1.6.0 (both log tag `[v12]`; the second fixes what the first run found), tested through Home Assistant's services on the three Austin units, with a
second cloud session reading every unit every 5 s. Setpoints 60-64 F heat and 75-80 F cool, at least
1 C from the room.

Ids are replaced: serials by unit names, account, site, device, entry and automation ids by
placeholders. Unpack the `.gz` files with `gunzip -k`. Times are UTC in the run logs and US Central in
the Home Assistant logs (UTC-6).

| File | What |
|---|---|
| `asked-20261222T153656Z-run.*` | first run, 15:37-18:27 UTC, 66 trials: 57 right, 2 repaired, 7 not as asked; rc 0 |
| `again-20261222T185523Z-run.*` | second run, on the build with both losses fixed, 18:55-20:45 UTC, 39 trials: 38 right, 1 repaired; rc 0 |
| `asked-shown.txt`, `again-shown.txt` | `shown.py` over them: every time an entity showed something nobody asked for. The three in the second run are units turned off by the app 1 s after a `turn_on`; that off is right and shows late |
| `again-appoff.txt` | `appoff.py`: those trials, the cloud record next to what Home Assistant showed |
| `ha/ha-core-kumo-*.log.gz` | the integration's DEBUG log during both runs |
| `scripts/ha_break.py` | the test, plans `asked` and `again`; needs `kumo_lab.py` from [`../2026-12-21/scripts/`](../2026-12-21/scripts/README.md) |
| `scripts/shown.py`, `scripts/appoff.py` | read Home Assistant's recorder and compare; they need the site's address and token, not included |

## Where to look

- **The dropped `turn_on`:** first run, Living & Kitchen trial `b17 off_on_fast`, 17:47:10.
- **The app's value coming back:** first run, trials `recent_keep` (Primary Bedroom b10, Living &
  Kitchen b13); repaired in the second run, Second Floor b12, log 14:40:42 US Central.
- **A return from cool lost between two trials and repaired:** second run, Primary Bedroom, log
  13:06:25 US Central.

After each run the units were back on heat_cool 15.5/26.5 C (60/80 F) in a fresh report, both vacation
automations were on again and the temporary failsafe automation was deleted, each read back.

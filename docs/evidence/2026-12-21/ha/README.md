# HA data collected 2026-12-20 evening (read-only)

- `history_<unit>.json`: Austin HA recorder history, every state and attribute change, for the three climate entities, 2026-12-11 03:28 to 2026-12-21 03:28 UTC (`/api/history/period`, `significant_changes_only=0`). Context ids are not in this API's output.
- HA core log: the journal on Austin no longer reaches Dec 20 16:20-16:30 or earlier (0 lines found for 16:2x); the Dec 14, Dec 18 and Dec 20 slices requested are not retained beyond what `docs/evidence/2026-12-20/logs/ha-core-kumo-*.log.gz` already holds (to Dec 20 12:45).
- Finding: at 22:25:55-57 UTC (16:25:55-57 CT) all three units changed within 2.6 s from Jack's 16:22 app values (60/78, 60/77, 62/80) back to 60/80, with no automation triggered in the logbook. One source set all three back; the Second Floor part of that is the 16:25:58 command signature in `docs/evidence/2026-12-20/logs/app.jsonl` (realValues held 25.5 until 16:26:12, record back to 26.5 at 16:27:21).

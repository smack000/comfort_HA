# Changelog

## [1.7.0] - 2026-12-27

Log tag `[v18]`; the code is the build tested live as `[v17]`.

### Changed
- **A change stays shown until it has failed.** In heat_cool the adapter can bring older setpoints back for a while, up to about 107 s after a command, or turn a unit that was just turned off back on. The integration already put that right, but meanwhile the entity showed what the unit reported, so a setpoint jumped back to the old value and an `off` showed as running, as in the Comfort app. Now the entity keeps showing the setpoints, mode or `off` that was sent while the check behind it can still put it right. What the unit reports shows, at once, when that has failed: after the last resend, when a resend is refused, or when no usable report comes. Limits: a unit running again after an `off` shows as off until it is turned off again, normally within two minutes; someone who sets a unit back, elsewhere, to a setpoint it had in the last 15 minutes does not see that in Home Assistant while the check runs (3 minutes), and one from the last command or so is overridden by the check, as before; after a request that was cut off nothing is sent again, and older setpoints that came back show within 3 minutes.
- **A command stays shown until the unit itself reports it.** The read 1 s after a send shows the command because the cloud writes it into the record at once, and that ended its time as pending. The unit's next report can still be from before the command, so the entity flipped back for about 5 s (a unit turned off showed as cooling again). This happened in every mode and for every setting. Such a read (`updatedAt` not newer than the moment the cloud took the command, or the setting still in `realValues`) no longer ends what is shown; a report does, or 30 s after the send, since a command that changes nothing may get no report. If the last report shows something else at that point, the unit is read once more first. Limit: a change made elsewhere within those 30 s can show that much later. In the two break tests of 2026-12-21, both causes together made the entity show something nobody asked for in 113 of 153 trials.
- **Calls go by the mode that is shown.** Setpoints set while a unit has fallen out of that mode are sent with it. If that was heat_cool, the unit is read once more first; if someone has turned it off or chosen another mode by then, or the read fails, nothing is sent and the call fails (a range that waited: a WARNING). A unit that turned itself back on after an `off` shows as off, so `turn_on` takes it back to the mode before it, and a temperature without a mode is refused, as for any unit that is off.

### Fixed
- **A return to heat_cool that the unit did not take is sent again.** Turned on 10 s after an `off` (Austin, 2026-12-22), a unit came back in `cool` and stayed there; the settle check took that for a change made elsewhere. Now heat_cool sent to a unit in another mode or off, by `turn_on` or a mode change too, is checked after 3 minutes with the setpoints sent along, and sent again once if the unit fell back to cool or heat, on setpoints it was told before, within 2 minutes of the command. A unit that is off is left alone, unless the cloud dropped the command (next point). Limit: someone who sets it to cool or heat elsewhere in those 2 minutes, on the same setpoints, is overridden once.
- **A `turn_on` or mode change the cloud dropped is sent again.** Austin, 2026-12-22, 1 of 30 trials of `turn_on` 10 s after an `off`: the cloud showed the command, then took it back, and the unit never heard of it and stayed off. The record then shows the old mode with exactly the `updatedAt` it got for the command; anything the unit reports, or an `off` or turn-on made elsewhere, would have moved it. Such a mode is sent again once, with its setpoints, whichever mode it is: `off`, cool, heat, dry and fan only too, also with no heat_cool command near. The cloud held the dropped command for about 150 s, so the unit is read 160 s after a plain mode change (3 minutes after heat_cool), and again if the command is still waiting there; normally that is one more read per mode change. A range set after such a drop goes out with heat_cool too, instead of alone to a unit that is off, unless one more read shows that someone has changed the unit since. Limits: a switch between running modes made elsewhere before the unit's first report, normally a few seconds, is undone once; an `off` dropped twice in a row shows as off for about 5 minutes; a report from the unit just before that read hides the drop.
  An `off` counts as such a drop only if the unit was off when the command went out: Austin, 2026-12-26, 2 of 6 trials, a unit turned off in the app seconds before a waiting range went out was turned on again 3 minutes later. Limit: a mode set in Home Assistant within seconds of an `off` in the app that no report has shown yet is not sent again if the cloud drops it; the unit stays off, and shows as off.
- **A waiting call that names heat_cool no longer goes out after the unit was turned off elsewhere.** It could turn the unit back on up to 2 minutes after an `off` in the app. One made after that `off` still goes out.
- **A command that waited no longer turns a unit back on that was turned off meanwhile.** Austin, 2026-12-26, 1 of 17 trials with a forced 10 s wait: the `off` in the app was in the cloud's record, but nothing had shown it to Home Assistant. A command that can turn a unit on now reads the unit right before it goes out if it waited, and is dropped if the unit was turned off elsewhere. An `off` from Home Assistant clears a mode that still waits.
- **A setpoint from the app that a Home Assistant change replaced, and that comes back, is sent again.** The adapter can bring that value back too (2 of 3 trials), and the check took it for a new change made elsewhere. Limit: someone who sets the same value again elsewhere within 3 minutes of the Home Assistant change is overridden, at most twice.
- **A range that waits is still sent when the unit falls out of heat_cool by itself.** It was dropped as if someone had chosen the other mode, though its caller had been told it succeeded, and the entity went back to the older setpoints. It now goes out with heat_cool, when its wait is over.
- **A fan or vane change no longer fails with the setpoints it was sent with.** If those are no longer wanted when their request is about to go out, because someone chose another mode, the fan change now goes out alone. And setpoints whose unit falls out of heat_cool while their request waits for the rate limit or a new token take heat_cool along. Limit: a fan change 25 to 36 s after a setpoint change can bring the older setpoints back (7 of 33, 2026-12-26 and 27), which the check puts right after 3 to 6 minutes.
- **An `off` that failed stops the repair of the turn-on before it.** After a turn-on the cloud dropped, an `off` that could not be sent left the check running, which turned the unit on 2 minutes later. Now the turn-on is not repeated, and the unit shows as it is. Setpoints are still checked.
- **A change made just after a turn-on is no longer refused.** After 28 of 156 turn-ons at Austin the unit's next report, 0.5-4.5 s later, still said off, and the cloud refuses a setpoint or a fan speed for a unit that is off (HTTP 400). In heat_cool, setpoints now wait until the unit says it is on, and any other call refused that way is tried again for up to 15 s after the turn-on. If it still says off 30 s after the turn-on, it is taken as turned off elsewhere, and the setpoints are dropped with a WARNING. That late report also ended the check on the turn-on, so that a unit that then fell back to cool stayed there (once, 2026-12-25). An `off` made in the app just after a `turn_on` now shows after 30 s, at the next read, instead of after 3 minutes.
- **A repair is dropped if it is no longer called for when it is about to be sent.** Its request can wait up to a minute for the cloud's rate limit, or for a new token. A newer mode or setpoint, from Home Assistant or the app, now stops it, and so does the unit taking the command after all. It never shares a request with another call, such as a fan change.
- **A mode chosen in the app after the unit fell out of heat_cool is left alone.** If the unit had first fallen back to cool by itself, heat chosen in the app later than 2 minutes after the command was still taken for the unit's doing, and undone once. The same after an `off` made elsewhere, once Home Assistant has seen the unit in heat_cool: a unit then turned on again in cool stays in cool.
- **Incomplete data is not taken for an undone mode.** A pushed `off` without `updatedAt`, or a record without setpoints, could be. Neither was seen in 12,210 reads and 2,568 pushes.
- **A mode change no longer shows older setpoints for a moment** while it waits to be sent. What was sent was right.
- **Setpoints that may not have arrived are not sent with an `off`.** After a setpoint command that timed out, an `off` within 2 minutes that the unit undid was sent again together with those setpoints, and a mode change could carry them. Now the `off` goes without them, and a mode change carries the last setpoints the cloud took, or the timed-out ones once a read shows they arrived. A mode change also carries the setpoints that are shown, never older ones a late report brought back.
- **A value set elsewhere shows as soon as the settle check has found it**, also when the unit never reported the command before it; it could stay hidden for up to 2 more minutes.

## [1.6.0] - 2026-12-22

### Added
- **In heat_cool, a second setpoint change waits for the first.** The adapter applies a heat_cool command a second time, up to about 100 s after it was sent, and can so undo a different one sent in between: 11 of 36 pairs 5-65 s apart ended on the first command in the overnight test of 2026-12-21. Setpoints that differ from the last ones sent now wait until the unit reports those late enough to be more than an echo (15.5 s after the send), else 110 s, or 120 s if it reports others: 0 of 32 pairs lost in the live test, against 3 of 12 sent 20 s apart the same day. **The service call returns at once** and the entity shows the new values; a refusal afterwards is a WARNING in the log, not an error for the caller. Newer setpoints replace waiting ones. Off and mode changes go at once and take waiting setpoints along; fan and vane changes go past them (and start the wait again, once). A mode set in the app meanwhile drops them, with a WARNING. Not kept across a restart or reload. Diagnostics show the hold (`holds`). Evidence: `docs/cloud-behavior.md` section 3.10. Log tag `[v11]`.

### Fixed
- **`off` no longer waits behind a slow read.** The read 1 s after each command held the unit's queue, and one that timed out or got a 429 was tried again for up to 7 minutes. It is now tried once, apart from the queue.
- **The reconnect guard keeps the right value when a newer command is cancelled.** With two commands for the same setting waiting, cancelling the newer left its value in the guard instead of the older one's, which still went out.
- **A refused setpoint is no longer sent by the call behind it.** A mode change, `turn_on`, and a setpoint change that keeps the other setpoint all send the unit's setpoints along, so the cloud keeps them. Those values were copied when the call was made, from what Home Assistant showed, which includes commands the cloud had not yet accepted. Set 24 while the unit holds 19, then change the mode while the 24 is still out: if the cloud refused the 24, the mode change still sent 24. Now the values to keep are read when the request is built, from what the cloud accepted: the 19. A command whose request was cut off, or whose 5 minute window ended unreported, is not taken as accepted either. The same rule covers the mode: `set_temperature` with `hvac_mode` now sends the mode unless the cloud has accepted that mode, so it is not dropped when an earlier mode change is refused; it leaves the mode out only when both the accepted mode and the mode shown are already the one asked for and no mode change is still undecided (waiting, out, or cut off), since a waiting one can be dropped with its cancelled caller. `turn_on` still sends the mode shown, so it does not undo a mode change still on its way; if the cloud refuses that change, `turn_on` sends its mode once more. Reported by JoeQuantum in review of PR #9 (point 1).
- **The reconnect guard forgets a command that never went out.** It learns a command's values when the command is asked for, so that a reconnect puts the unit back in what it was told to be. A command the cloud refused, or one dropped with its cancelled caller before it was sent, used to stay in it, and a reconnect could then send values the unit was never given. It now goes back to what the unit holds for those keys, unless a newer command still waiting sets them.
- **A cancelled call no longer makes a command go out twice.** Commands queued behind a request go out with it. When the call that started the request was cancelled while it was out (an automation in `mode: restart` triggered again, a script stopped, Home Assistant stopping), the other calls' commands were put back in the queue and sent again, even if the cloud had already applied them; the second send could undo a change made at the remote in between. Now a request, once out, runs to its end in its own task. A cancelled call only stops waiting: its command and the others in the request are accepted or refused with the request, each other call gets the real result, the read 1 s after a successful request happens once (skipped, as before, when another command is already waiting to go out), and the integration sends nothing again. If the request itself is cut off (the integration unloads, Home Assistant stops), its commands stay shown until a read shows them or their window ends, the calls still waiting get an error saying it may or may not have reached the unit, and nothing is sent again. After Home Assistant starts shutting down, no new request goes out. Reported by JoeQuantum in review of PR #9 (point 2).

- **A heat_cool setpoint command the unit dropped is sent again.** In heat_cool the adapter can send a late report, up to about 100 s after a command, with setpoints from before it; in live tests about 1 command in 11 ended there, and the unit stayed on the old setpoints for 15 minutes and more (Austin 2026-12-18: 90 minutes, until the next schedule set them again). Three minutes after the last command to the unit (a setpoint command starts the check; any later command restarts the wait), the unit is read; a setpoint back on an older value (held before the check, sent and replaced, carried by a mode change just before, sent in the mode before a return to heat_cool, or the unit's last heat_cool one) gets the setpoints sent again (not one set elsewhere), at most twice, with a WARNING. Any other value, or a mode change, is left alone. While that check runs, a mode change or one-sided setpoint change carries the setpoints that were sent, not a stale report's. Evidence: `docs/cloud-behavior.md`, `docs/evidence/2026-12-20/`.
- **An `off` undone by a late heat_cool command is sent again.** The adapter's second application of a heat_cool command can also turn a unit that was just turned off back on, in cool (3 times in live tests on 2026-12-21, 50 to 99 s after the heat_cool command). An off or mode change sent within 2 minutes of a heat_cool command is now read once, 125 s after that command and at least 30 s after the mode change, and sent again once, with a WARNING, if the unit is running in the old mode or its setpoints are back on older ones. A mode or `turn_on` sent from Home Assistant meanwhile ends that check; setpoints alone do not cancel an off. `turn_on` during it goes back to the remembered mode (else heat_cool) with the setpoints that were sent, not the stale ones. Limits: the unit can run for a minute or so first, and someone who turns it on in the app during the check, on the same setpoints, is overridden once. Live test: 69 of 69 trials right, both undone offs repaired. Evidence: `docs/cloud-behavior.md` sections 3.11 and 3.12.
- **A command that may have arrived is not posted again by the cloud client.** A send-command that timed out was posted again after 60, 120 and 240 s, though the first may have reached the cloud; the retry held the unit's queue for minutes and could undo a change made meanwhile. Now a timeout, a dropped connection, an unreadable answer or a server error (5xx, which was taken as a plain refusal) ends it as cut off: shown until a read shows it or its window ends, the caller told it may or may not have arrived, nothing sent again. A connection that never opened is a plain failure, and a 401 is retried once after a new login.

- **A rate-limited command no longer holds the unit's queue for up to 7 minutes.** A send-command refused with 429 was tried again after 60, 120 and 240 s while every newer command for the unit waited, and then went out over whatever was set meanwhile. Now it is tried once more after 10 s, then refused with the error for its caller. Reads keep the long backoff, and no retry starts after shutdown.

### Changed
- A cancelled call no longer frees the unit at once: the next command for that unit waits for the request already out, as it does when nobody is cancelled (a minute or two at most: each request times out after 30 s, and a 429 is tried again once after 10 s).

## [1.5.0] - 2026-12-19

### Added
- **A unit that a cloud reconnect left in another mode, or with other setpoints, is put back.** At Austin on 2026-12-18 Living and Kitchen and Second Floor were marked `connected: false` at 11:44 CT, the cloud served placeholder records for them from 11:49, and their first real records (11:50:27 and 11:52:56) showed `heat` instead of `heat_cool`. No command had been sent, and they stayed in heat until a schedule set `heat_cool` at 17:30. On 2026-12-14 at 13:21 Primary Bedroom came back from a 2 minute drop in `heat` with `spCool` 23 instead of 24. The integration now remembers what each unit is meant to be in (mode, `spHeat`, `spCool`): from its real reports, and from every command sent to it, which a lagging report does not overwrite while the command is pending. A `connected: false` record or a placeholder (read or push) starts a watch. The first real report after the reconnect, with an `updatedAt` newer than every sign of the outage and every report before it, decides, once: a different mode gets the mode back, sent with the setpoints as Home Assistant sends every mode but `off` (`off` alone); the same mode with a setpoint more than 0.26 C off gets the setpoints back; a report as before is followed for 2 more minutes, or until 10 minutes after the reconnect if that comes first, and a different one in that time is still put back. It goes through the usual send queue (5 s gap, shown at once as pending), with a WARNING naming the unit, what it reported and what is sent. A mode or setpoints set through Home Assistant before or during the reconnect are what is put back; a command sent after the unit reported back as before ends the watch. A unit the cloud marks disconnected while it keeps reporting (its `updatedAt` moves past the disconnect) is followed: a wall-remote change then is kept. Not put back: an outage of more than 20 minutes after the unit's last real report (the wall remote works while the adapter is offline; an outage Home Assistant could not see counts as long); a first real report more than 10 minutes after the reconnect; a change more than 2 minutes after a report as before; a change with no sign of a reconnect before it (the 2026-12-14 03:13 changes on all three units); anything before the first real report after a Home Assistant start. Log tag `[v10]`.

### Fixed
- A unit that had just dropped showed available again for up to 5 minutes: the disconnect itself moves the device record's `updatedAt`, which the availability rule took for the unit reporting (2026-12-18: unavailable at 11:44:42, available at 11:45:42 while still disconnected; 2026-12-16: Second Floor's 20 s drop never showed). While the cloud says `connected: false`, a record now shows the unit reporting only if its `updatedAt` is more than 1 s after its `lastStatusChangeAt` (the cloud's connect/disconnect stamp) and newer than the `updatedAt` the record had when the unit was first seen to drop (a status push carries no `lastStatusChangeAt`), within the old 5 minute limit. This follows the flag the entities use (the device record's, else the adapter's). It relies on the disconnect moving `lastStatusChangeAt`, seen so far only on reconnects: if it does not, a drop seen by polling shows available again a minute later, as before, and the 20-minute outage limit can start up to 5 minutes late. Without those fields the old rule applies. Side effects: a working unit the cloud marks disconnected is unavailable until its next report, and Home Assistant skips service calls to an unavailable entity, so a schedule that fires then does nothing.
- A placeholder record's null `spHeat` / `spCool` / `spAuto` were kept as readings, so the climate entity showed no setpoints until the first real record (Second Floor, 11:49-11:53 CT 2026-12-18), and a mode change sent meanwhile carried no setpoints. They now keep the previous values, like the other placeholder fields; they never confirm a pending setpoint command.

## [1.4.3] - 2026-12-16

### Changed
- The climate entity no longer logs `fanSpeed`, the presented fan mode and `airDirection` at DEBUG on every state read. Those lines were 108 of the 146 lines the integration logged in Austin's log after the 1.4.2 restart. Commands are still logged as they are sent.
- Internal simplification of the pending-command code, no change in behavior except that the order of `spCool` and `spHeat` in a `set_temperature` payload can differ from 1.4.2 (same keys and values; seen in the DEBUG line and the request body): the read path is one step (`_take_read` fills placeholders, keeps the record and clears the commands the read shows), a command's ended window is one field, the mid-send cancel handling and `shown_by` are flatter, the unused `failed` state is gone, and `set_temperature` carries the held setpoints through one helper. The three files are 81 lines shorter.
- Five small simplifications taken from JoeQuantum's code, no change in behavior: the unused fan-speed, air-direction and ID constants are gone; the coordinator passes `config_entry` straight to Home Assistant; `min_temp` and `max_temp` use the entity's one unit conversion; a failed side fetch (profile, status, notification preferences, wireless sensor) takes last poll's value in the loop that notices the failure; and the mode match checks power first. The push client also uses the coordinator's timestamp parser. 69 lines shorter.

### Fixed
- A command whose call was cancelled while its request was out stayed shown with its own value even when that request carried a newer value for the same setting from another call (set 22, then 24, sent as one request with 24). If the second call was cancelled too, the entity showed 22, which was never sent, for up to 5 minutes, because the unit reported 24. The kept command now shows the value the request carried.
- Home Assistant 2026.12 warned that the integration set `DeviceInfo['model']` after creating it, which is deprecated. The device info is now built in one call, with the same values.

## [1.4.2] - 2026-12-15

### Added
- **Diagnostics** for the config entry and for each unit, with credentials, tokens, serials, network details, names and IDs redacted. Includes the cloud-push connection state. From JoeQuantum's `diagnostics.py`; the push client counts events again for it. Diagnostics also download while the entry is not loaded (setup retrying), with the entry and its state only.

### Changed
- **Sensor names follow the device name.** Sensors use short names ("Temperature") after the device's name, so a unit renamed in Home Assistant renames its sensors. At Austin, 10 sensor friendly names (5 per renamed unit) lose the repeated cloud name (for example "Living and Kitchen Livingkitchen Temperature" becomes "Living and Kitchen Temperature"). Entity IDs and unique IDs are unchanged.
- Climate and sensors share one base entity (`entity.py`, from JoeQuantum) and one device description; sensors now also report the unit's model, firmware profile and serial number on the device. A unit with no model reported shows none instead of "Unknown Model", and a failed first read or a missing model no longer blanks the model, profile and serial on the device or stops the unit's entities from being added.
- The Mitsubishi Fahrenheit/Celsius tables moved to `temperature.py` (same tables as JoeQuantum's), unchanged.

### Fixed
- **Each command has its own 5-minute window.** The window ran from the unit's newest accepted command, so a command no read shows (a fan speed the unit ignores, say) stayed shown for as long as other commands to that unit kept coming, with every command behind it held too, and a change made at the remote meanwhile was hidden. Fable reproduced it holding for 5 windows with a queue of 9. Now each command not shown by then gets one more read attempt about 5 minutes after the cloud accepted it, and is dropped by the first successful read started after that (or when the attempt fails); a read already out when the window ended can still clear it only by showing it. That read also clears, in the same step, the run of later commands it shows, up to the first one it does not (they used to wait for another read). A read that clears the oldest command re-times the window for the next one. Windows ending within 10 s of the one being ended can share its read, so a mode change and the setpoints sent 5 s after it still cost one read; a window shared this way ends up to 10 s early.
- A read that started before the cloud accepted a command could clear it, if the value it carried happened to match: a slow read holding 22, then a change elsewhere, then a command for 22, cleared the command against the old reading. A read now clears only commands accepted before it started.
- The translation source file was misnamed `string.json`; it is `strings.json`. It now matches `translations/en.json`.

## [1.4.1] - 2026-12-15

### Fixed
- A command for a unit that left the account during the 5 s wait between sends was sent with an empty payload, and the call reported success. The call now fails with "was dropped from the account while the command waited".
- A send, or a failed send, while the read at the end of a pending window was out started a second full poll right after it (Fable reproduced three polls where there should be one).

### Changed
- Internal cleanup of the pending-command code, no change in behavior: the command class and its matching rules are in `pending.py`; the poll and the single-unit read share one read step; one helper takes commands off a unit's queue; `created` is now `accepted_at`, set when the cloud accepts the command (or when its sender is cancelled mid-send, as before); the repeated setpoint-carrying code in `climate.py` is one helper; stale comments, unused fields and a redundant branch are gone. One DEBUG line now reads `send for <serial>` instead of `send_command_and_refresh for <serial>`.

## [1.4.0] - 2026-12-15

### Added
- **Cloud push.** Device changes arrive over the Kumo Cloud Socket.IO service within seconds. The 60-second poll keeps running on its own schedule as the fallback; a push never postpones it. Reconnects back off from 2 to 60 s. A token the socket refuses is refreshed at most once (never a password login; the poll still does that and starts re-authentication). A push never clears a pending command: as in 1.3.3, only a successful read clears it, when its own data and the record kept both show the command (a failed read clears nothing; a placeholder field is judged on earlier reads only), so a lagging read cannot bring the old value back. The socket is closed when Home Assistant stops. New requirement: `python-socketio[client]>=5.11.0`.
- **`turn_on` restores the last mode set through Home Assistant** (`set_hvac_mode`, or `set_temperature` with `hvac_mode`) when the unit is off and still offers that mode. A running unit keeps its mode. The memory is lost on a Home Assistant restart.
- **Rotated tokens are saved** into the config entry on every login and refresh, without reloading the entry, and never over tokens a re-authentication saved meanwhile.

### Changed
- **Availability:** a unit the cloud reports as `connected: false` stays available while its device record's `updatedAt` is at most 300 s old (up to 5 s in the future still counts, for cloud clock skew), and goes unavailable when that window ends even if no poll succeeds.
- **An older read never overwrites a newer value.** Reads and pushes are compared field by field by `updatedAt` and by when they were observed; one observed more than 300 s after the held value always wins.
- **Breaking:** the climate entity's custom `humidity` attribute is replaced by the standard `current_humidity`. Templates using `state_attr(climate.x, 'humidity')` must switch (none existed at Austin as of 2026-12-15).
- The device-detail DEBUG lines also log `connected` and `updatedAt`.

### Fixed
- A single-unit read that finished after the unit left the zone list put the unit back.
- A token refresh or API request answered with a JSON content type but a body that is not JSON raised a raw `ValueError`; it is now a connection error.

### Credits
- Ported from [JoeQuantum/comfort_HA](https://github.com/JoeQuantum/comfort_HA) `e952cd2` (JoeQuantum, Ben Porter, Kris Anderson), MIT.

## [1.3.3] - 2026-12-08

Fixes from a second review of 1.3.2.

### Fixed
- **Commands are kept per caller until the cloud reports them.** Pending commands sit in a per-unit queue and are shown over the cloud's report. A report clears only leading commands the cloud already accepted, checked only against keys no later command sets again. The 5-minute window starts when the cloud accepts a command; at its end the unit is read before expired commands are dropped. A command still waiting to be sent is never expired, and a window is armed only from accepted commands (a slow send no longer caused back-to-back polls).
- Every caller gets its own result: a failed send raises in each call it carried, and a cancelled caller no longer drops the others' commands.
- `turn_on` from off shows the unit on at once, so a `set_temperature` right after it is sent instead of dropped.
- A 401 on a command re-authenticates and sends once more; re-authentication holds the API's refresh lock; stored tokens are refreshed before first use.
- **`set_temperature` refuses** a setpoint outside its mode's limits, a range outside `heat_cool`, a single temperature in `heat_cool`, dry or fan, and NaN (`ServiceValidationError`). A single temperature sent to a unit that is off now fails instead of being ignored.

## [1.3.2] - 2026-12-08

Fixes from a code review against a live install's logs. Tests are in `tests/` (`pytest`; they run against the real Home Assistant package with a fake cloud).

### Fixed
- **Placeholder records no longer show as `off`.** While an adapter reconnects the cloud can serve one record with `operationMode`, `fanSpeed` and `airDirection` set to the string `unset` and `roomTemp` 0. The climate entity reported hvac mode `off` and 32 °F / 0 °C for that poll. Those fields now keep the previous poll's value (unknown if there is none) and a warning is logged.
- An operation mode the integration does not know is reported as unknown, not `off`.
- A wrong password on login is an authentication error again. The catch-all in `login()` re-wrapped it as a connection error, so the config flow said "cannot connect" and setup retried forever instead of starting re-authentication.
- A 401 during polling is retried once, not recursively without limit. If the refresh token is rejected the integration logs in again with the stored credentials; if those are rejected Home Assistant starts its re-authentication flow. Before, a rejected refresh token failed every poll until a restart.
- Connection failures (DNS timeout, refused or dropped connection) are reported as `Error communicating with API`, not `Unexpected error`, including when they happen inside the token refresh or while sending a command.
- Parallel requests no longer each start their own token refresh; the token is also re-checked before each retry of a request.
- A command that fails no longer leaves the commands queued behind it stranded, to be sent right after the next, newer command. Queued commands are sent, then the error is raised. If the sending task is cancelled, the queued commands are dropped with a warning.
- After a failed command the entity shows the cloud's values again at once. The optimistic values used to stay on screen for up to a minute.
- A failed `/profile`, `/status`, `/sensor` or notification-preferences request keeps the previous data, as the device record already did. One failed profile request used to remove `heat_cool` from `hvac_modes` and reset min/max setpoints for a poll.
- Supported features follow the current device profile. They used to be fixed when the entity was created, so a failed first profile fetch removed fan, vane and target-range support until a restart.
- `climate.turn_on` on a unit reporting `autoHeat` / `autoCool` sends `auto`, not the reported sub-state.

### Changed
- The climate entity implements Home Assistant 2026.11's `native_temperature_unit`, `native_current_temperature`, `native_target_temperature`, `native_target_temperature_high` and `native_target_temperature_low`. The old names stop working in Home Assistant 2027.11. Older Home Assistant versions still get the old names.
- The config entry is passed to the coordinator explicitly.

## [1.3.1] - 2026-07-11

### Fixed
- `async_set_temperature` now honors an `hvac_mode` kwarg passed to `climate.set_temperature` (issue #1). The requested mode is folded into the same command batch as the setpoints, so a one-shot `set_temperature(hvac_mode=heat_cool, target_temp_low, target_temp_high)` on a unit currently in `cool`/`heat` correctly switches it to `heat_cool` and applies the range — previously the `hvac_mode` kwarg was ignored (the current mode was read from `self.hvac_mode`) and the call silently did nothing.
- Supplying `target_temp_low`/`target_temp_high` in a single-setpoint mode now logs a warning instead of silently dropping the range.

## [1.3.0] - 2026-06-02

### Added
- Versioned log output: all log messages prefixed with `[vN]` via `_VersionedLogger` adapter for easy correlation across HA log files

### Changed
- All state reads (`current_temperature`, `target_temperature`, `hvac_mode`, `hvac_action`, `fan_mode`, `swing_mode`) now read exclusively from `device_data` (GET /devices/{serial}) — the fresher, more complete source
- Adapter zone data is no longer written back during command dispatch or post-command refresh
- Command cache eviction replaced with a 60-second TTL (previously compared against server `updatedAt` timestamp, would often lag)
- lock and 5-second minimum gap between consecutive commands to the same device — prevents duplicate or out-of-order commands from rapid UI changes
- `available()` now checks for cached zone/device data in memory rather than gating on `last_update_success`, keeping entities available through transient API poll failures
- `temperature_unit` reads from `hass.config.units.temperature_unit` at runtime (previously computed once at setup)
- HVAC action dead-band is unit-aware: 1.0 °F in Fahrenheit mode, 0.5 °C in Celsius mode

### Fixed
- `roomTemp`, `spCool`, `spHeat` were incorrectly read from the zone adapter instead of device_data, causing temperature display lag and setpoint flicker after changes
- Transient per-device fetch failures (500s, timeouts) no longer wipe device state; previous device_data is preserved until a successful poll

## [1.1.0] - 2026-03-09

### Added
- Mitsubishi proprietary F/C temperature lookup tables (ekiczek PR #23, PR #199)
- Fan speed mapping: API values now correctly translate to Comfort app labels
- Vane position mapping: API values now correctly translate to Comfort app labels
- Command caching with `updatedAt` comparison to prevent state bounce (smack000)
- Standalone temperature and humidity sensor entities per zone (smack000)
- Wireless sensor support: battery level, signal strength (RSSI), temperature, and humidity
  from PAC-USWHS003-TH-1 sensors via /v3/devices/{serial}/sensor endpoint
- Diagnostic sensors: WiFi adapter firmware version and signal strength via /v3/devices/{serial}/status
- Filter maintenance tracking via /v3/zones/{id}/notification-preferences
- Updated API app version from 3.0.9 to 3.2.4 to match current Comfort app
- Auto heat/cool mode with dual setpoint support (smack000 / tw3rp)
- Refactored architecture: API client and coordinator in separate modules (smack000)
- API retry logic with exponential backoff for 429 rate limits (smack000 / tw3rp)
- Improved entity availability: prevents false automation triggers during transient API errors (tw3rp)
- Debug logging for fan speed and vane position translations

### Fixed
- Temperature setpoints now match the Comfort app exactly (no more ~1 F drift)
- Fan speed display matches Comfort app labels (was showing raw API values)
- Vane position display matches Comfort app labels (was showing raw API values)
- State bouncing after sending commands (cached commands maintained until server confirms)
- Sensor entities now inherit from CoordinatorEntity for automatic updates

## [0.1.1-alpha.1] - Previous upstream release
- Initial Kumo Cloud V3 API integration by jjustinwilson

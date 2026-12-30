# Mitsubishi Comfort Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)

Fork of [jjustinwilson/comfort_HA](https://github.com/jjustinwilson/comfort_HA) with the following fixes and enhancements:

## What's different in this fork

### Cloud push, with the poll as fallback
The integration listens to the same Socket.IO service the Comfort app uses (`socket-prod.kumocloud.com`), so changes made at the unit, on a wall controller or in the app show up within seconds. The 60-second poll keeps running on its own schedule; a push never postpones it, so if the socket drops silently the poll still keeps every entity current. Needs the `python-socketio[client]` package, which Home Assistant installs from `manifest.json`.

An older value never replaces a newer one: every read and push is compared by the cloud's `updatedAt` and by when it was observed. A record observed more than 5 minutes after the held value always wins, so a record the cloud rolls back is shown again at the first successful read more than 5 minutes after the value it replaces was seen.

### Pending commands
How the cloud and the unit's adapter actually report a command (including why the cloud's own
record cannot confirm one, and how a command in heat_cool can be lost) is written up in
[docs/cloud-behavior.md](docs/cloud-behavior.md).

A command shows on the entity at once and stays shown until a successful read reports it (a push never clears it, so a lagging read cannot bring the old value back), or until 5 minutes after the cloud accepted it; then the unit is read again. A read that shows only the cloud's own copy of the command (`updatedAt` not moved) is not yet the unit's answer: the command then stays shown until the unit reports it, or 30 s after the send, so a change made elsewhere in those 30 s shows a little later. Each command has its own 5 minutes: later commands to the unit do not extend it. Windows ending within 10 s of the one being ended can share its read, so a command's window can end up to 10 s early. Sends to one unit go one at a time, at least 5 seconds apart, and each caller gets its own result.

### Setpoints in heat_cool wait for the ones before them
In heat_cool the unit's adapter applies a setpoint command a second time, up to about 100 s later, and that can undo a different command sent in between: in live tests, pairs 5-65 s apart ended on the first command about 3 times in 10. So when setpoints are changed again within two minutes of the last change, the new ones wait until the unit confirms the earlier ones, usually 30-110 s, 120 s at most (0 of 32 lost in the live test). The entity shows the new setpoints at once and the service call returns at once; if the cloud refuses them later, that is a WARNING in the log and the entity goes back to what the unit reports. Changing them again while they wait replaces them. Turning the unit off or changing its mode never waits, and takes waiting setpoints along; fan and vane changes do not wait either, but one made while setpoints wait starts their wait again, once. A fan change 25 to 36 s after a setpoint change can bring the older setpoints back (7 of 33 in live tests; none at 5 s): the check below sends the new ones again after 3 minutes, which can take another 2 minutes to hold, and the entity shows them all along. A mode set in the Comfort app meanwhile drops them, and so does a change there to a setpoint they set (WARNING in the log; the entity shows the unit at once), also once they are released and about to go out. The other side of a one-sided change is not dropped for that: it goes out as the unit has it when the request leaves, also when that was set in the app, unless the range would then be inverted (WARNING; nothing is sent). A one-sided change is refused at the call if it would put the low setpoint at or above the high one shown. Limits: a setpoint changed there to a value the unit had in the 15 minutes before cannot be told from a late report, and is overwritten by them; a change there that Home Assistant never saw, brought back later by a late report, drops them too. Waiting setpoints are not sent if Home Assistant stops or the integration reloads. While something waits, the unit is read every 5 s.

### A dropped heat_cool setpoint is sent again
In heat_cool the unit's adapter keeps its own copy of the two setpoints, and in live tests about 1 command in 11 ended with the unit (or at least its cloud record) back on older setpoints after a late, stale report. Nothing in the record marks that report as stale. So after a setpoint command to a unit in heat_cool, the integration reads the unit 3 minutes after the last command to it (any later command restarts the wait). If a setpoint is back on a value from before (one the unit held before the command, also when it was set in the app, one Home Assistant sent and then replaced, one a mode change just before carried, one sent in the mode the unit was in before, or the one it last had in heat_cool), that setpoint is sent again, with the other one unless it was set elsewhere, at most twice, each with a WARNING; a resend fixed every loss it was tried on. Any other value was set elsewhere (the Comfort app, a remote) and is left alone, as is a mode change. Until then, a mode change or a one-sided setpoint change carries the setpoints that were sent, not the stale ones, and the entity keeps showing them: the reported value shows only once the resends have failed. The same goes for an `off` or mode change that a late command undid. A change made elsewhere shows at once, unless it is to a setpoint the unit had in the last 15 minutes: that looks like a late report and shows when the check has read the unit. Heat_cool sent to a unit in another mode or off is checked the same way, mode included, and sent again once if the unit fell back to cool or heat within 2 minutes, or if the cloud dropped the command before the unit got it (its record is back on the old mode, with the `updatedAt` it had for the command). An `off` counts as such a drop only if the unit was off, or had been told to be, when the command went out: otherwise someone turned it off, and it stays off. Any other mode change, `off` included, is read after 160 s for that last case only: if the cloud dropped it, it is sent again once, with its setpoints; whatever else the unit does by then is left alone. Setpoints are not checked in cool and heat (no stale reports seen; heat in 24 live trials) or the other modes; a check ends if any request to the unit is cut off, since what the unit holds is then unknown. Limits: someone who sets a unit back to a value Home Assistant sent or replaced in the last few minutes looks the same as a lost command and is overridden; a unit turned off in the app within a few seconds of a `turn_on`, before it reported that it is on, stays off, but shows as on for 30 s and until the next read after that. Setpoints set right after a `turn_on` wait until the unit reports that it is on.

An `off` or another mode sent within 2 minutes of a heat_cool command is checked too, because the adapter can apply that command late and turn the unit back on. It is read once, about 2 minutes after the heat_cool command, and sent again once if it was undone. Limits: the unit can run for a minute or so before it is turned off again, and shows as off meanwhile; and someone who turns it back on, or picks another mode, in the app before that read (up to 2½ minutes after the heat_cool command), on the same setpoints, is overridden once, unless a read caught that mode while it was still on its way to the unit: then the check ends and the entity shows the unit. A change made in the app within a minute or so of one from Home Assistant can still be lost: nothing tells the integration which of the two was meant.

A command whose request timed out, whose connection dropped, whose answer could not be read, or that got a server error (5xx) is not posted again by the cloud client (it may have arrived); the caller gets an error saying so. A command refused with 429 is tried once more after 10 s, then refused; a 401 is retried once after a new login. A command that can turn a unit on and waited (for that, a new token, or the command before it) reads the unit again right before it goes out, and is dropped if the unit was turned off elsewhere meanwhile. For setpoints that take heat_cool along that is after 2 s, for a mode asked for in Home Assistant after 6 s: the call then fails with "turned off elsewhere while this waited". An `off` from Home Assistant clears a mode that still waits, too. A resend of the check above, and setpoints that waited in heat_cool, read the unit the same way after 2 s: a resend no longer called for is not sent, nor one whose heat setpoint would not be below the cool one the unit now has (it may have been changed in the app); that check then ends with a WARNING. Nothing goes out to a unit that left the account while its command waited, even if it came back under the same serial, or after Home Assistant started stopping. Limits: an `off` elsewhere in the moment between that read and the send, or hidden by a late report; one made just before the call but reported after it also drops the call; another running mode chosen elsewhere meanwhile is replaced by a mode asked for here; and a mode that waits less than 6 s goes out as asked.

### Mode and setpoints put back after a cloud reconnect
A unit's adapter sometimes drops off the cloud and comes back with the unit in another mode (heat or cool instead of heat_cool), or with a setpoint moved, with nothing having sent a command. The integration remembers what each unit is meant to be in: its mode and heat and cool setpoints, from its reports and from every command sent to it. From the first sign of a reconnect (the cloud marks the unit `connected: false`, or serves a placeholder record) it watches the unit. The first real report after the reconnect decides, once: in another mode, the mode is sent back with the setpoints (the way Home Assistant sends every mode but `off`, which goes alone); in the same mode with a setpoint more than 0.26 C off, the setpoints are sent back. Each restore logs a WARNING.

Not put back: an outage longer than 20 minutes after the unit last reported (the wall remote works while the adapter is offline, so a change made then is real); a first report more than 10 minutes after the reconnect; a change made more than 2 minutes after the unit reported back as before, or more than 10 minutes after the reconnect, whichever comes first; a change with no reconnect before it. A mode or setpoints set through Home Assistant before or during the reconnect are what is put back, not the old ones. A unit the cloud marks disconnected while it keeps reporting is followed until the reconnect: what it reports then is what is put back. After the reconnect it is not, so a change at the wall while the cloud again marks a working unit disconnected, within 20 minutes of the first drop, can be put back. A setpoint changed in the Comfort app during the reconnect cannot be told from one the reconnect caused, and is put back. After a brief disconnect that leaves `updatedAt` unchanged, nothing newer may come to close the watch early, so a change at the wall within 10 minutes of it can be put back. The memory does not survive a Home Assistant restart.

### Dry in a cold room
In live tests at 16.5-18.5 C (62-65 F) the units left `dry` by themselves, within two minutes, and went back to the mode they were in before (22 of 22, 2026-12-25). Sending it again does not help, so the integration does not, except once within 2 minutes of a heat_cool command, when it cannot tell the two apart. The entity then shows the mode the unit is in. Whether `dry` stays in a warm room was not tested.

### turn_on restores the last mode
Turning on a unit that is off restores the last mode set through Home Assistant (`set_hvac_mode`, or `set_temperature` with `hvac_mode`), if the unit still offers it. A unit that is already running keeps its current mode. The memory survives a reload of the integration but not a Home Assistant restart; without it, `turn_on` uses the reported mode, or cool.

### Rotated tokens are saved
The cloud replaces the refresh token on every refresh. Each new pair is saved into the config entry, so a restart starts from a working token instead of logging in again.

### Humidity as `current_humidity` (breaking in the next release)
The climate entity reports room humidity as the standard `current_humidity` attribute (from the device record, else the zone adapter). The custom `humidity` attribute is gone: templates using `state_attr('climate.x', 'humidity')` must use `current_humidity`.

### Resilient entity availability
`available()` checks whether cached zone/device data exists in memory rather than gating on `last_update_success`. This keeps entities available and showing their last-known state through transient API poll failures, instead of going unavailable and losing the current state display.

The cloud can report `connected: false` for a unit that is working. Such a unit stays available while its device record shows it reporting: an `updatedAt` at most 5 minutes old, written after the disconnect: more than 1 s after the record's `lastStatusChangeAt` when it has one, and newer than the record the unit was first seen to drop with when that was seen. Each check applies only when its stamp is known; with neither, a recent `updatedAt` is enough, as before. It goes unavailable when the record is older, from the disconnect itself, missing or unreadable, even if no poll succeeds in the meantime. So a unit that drops shows unavailable until it reconnects or reports, and a working unit the cloud marks disconnected is unavailable until its next report; Home Assistant skips service calls to an unavailable entity, so a schedule that fires then does nothing. `updatedAt` moves when the unit's adapter reports to the cloud, and when the cloud marks it connected or disconnected: a command changes the cloud record at once but leaves `updatedAt` alone until the adapter takes it (seen live 2026-12-15, about 3 s later), so a dead adapter's record ages and the unit goes unavailable.

### Sensor names follow the device
Every entity of a unit (climate and sensors) shares one device and one base class (`entity.py`). Sensors carry short names ("Temperature", "Humidity", "Firmware", ...) that Home Assistant puts after the device name, so a unit renamed in Home Assistant renames its sensors too: "Living and Kitchen Temperature", not "Living and Kitchen Livingkitchen Temperature". Entity IDs and unique IDs do not change. A sensor whose own name was set in Home Assistant keeps that name; clear it on the entity to follow the device again.

### Diagnostics
Download diagnostics for the config entry or for one unit from its device page. Credentials, tokens, serial numbers, network details, names and site/zone IDs are redacted; units and zones are labelled `device_1`, `zone_1`, and so on. The cloud-push state (connected, subscribed units, connects, events, seconds since the last event) is included. Diagnostics download also while the entry is not loaded (setup retrying, re-authentication), with the entry and its state only. Look over a download before sharing it: redaction covers the fields this integration knows of, not every field the cloud may add.

### Dynamic temperature unit
`temperature_unit` reads from `hass.config.units.temperature_unit` at runtime rather than being computed once at setup. Correctly reflects any change to HA's unit system without requiring a restart.

### Unit-aware HVAC action dead-band
The dead-band used to determine whether the unit is actively heating or cooling is 1.0 °F when HA is configured in Fahrenheit and 0.5 °C in Celsius, matching the resolution of the Kumo Cloud API in each unit system.

### Single source of truth for device state
All state properties (temperature, setpoints, HVAC mode, fan speed, vane position) read exclusively from `GET /devices/{serial}` — the fresher, more complete API endpoint. Zone adapter data (`GET /zones`) is no longer used for state reads. Transient fetch failures preserve the last-known device state rather than blanking it out.

### Versioned log output
All log messages are prefixed with `[vN]` (where N is `LOG_VERSION` in `const.py`) via a `_VersionedLogger` adapter. Makes it straightforward to correlate log entries from a specific deployment when troubleshooting across HA log files.

## Installation

### HACS (Recommended)

1. Install [HACS](https://hacs.xyz) if you haven't already
2. Go to HACS > Integrations > 3 dots menu > Custom repositories
3. Add `smack000/comfort_HA` with category "Integration"
4. Search for "Mitsubishi Comfort" and install
5. Restart Home Assistant

### Manual

1. Copy the `custom_components/kumo_cloud` folder to your HA `custom_components` directory
2. Restart Home Assistant

## Configuration

1. Go to Settings > Devices & Services > Add Integration
2. Search for "Mitsubishi Comfort"
3. Enter your Kumo Cloud / Comfort app credentials
4. Select your site if you have multiple

## Fan Speed Reference

| HA Label | Comfort App | API Value |
|----------|-------------|-----------|
| auto     | Auto        | auto      |
| quiet    | Quiet       | superQuiet |
| low      | Low         | quiet     |
| medium   | Medium      | low       |
| high     | High        | powerful  |
| powerful | Powerful    | superPowerful |

## Vane Position Reference

| HA Label | Comfort App | API Value |
|----------|-------------|-----------|
| auto     | Auto        | auto      |
| swing    | Swing       | swing     |
| lowest   | Lowest      | vertical  |
| low      | Low         | midvertical |
| middle   | Middle      | midpoint  |
| high     | High        | midhorizontal |
| highest  | Highest     | horizontal |

## Credits

- [jjustinwilson](https://github.com/jjustinwilson/comfort_HA) - Original integration and V3 API reverse engineering
- [ekiczek](https://github.com/ekiczek/comfort_HA) - Mitsubishi F/C temperature lookup tables (PR #23, hass-kumo PR #199)
- [smack000](https://github.com/smack000/comfort_HA) - Command caching, coordinator refactor, sensors, auto heat/cool mode
- [tw3rp](https://github.com/jjustinwilson/comfort_HA/pull/2#issuecomment-2974732965) - Dual setpoint support for auto heat/cool, improved entity availability, API rate limiting with exponential backoff
- [JoeQuantum](https://github.com/JoeQuantum/comfort_HA), Ben Porter and Kris Anderson - Cloud push over Socket.IO, last-mode memory for `turn_on`, the recent-telemetry availability rule, saving rotated tokens, and `current_humidity` (ported from `e952cd2`, MIT)

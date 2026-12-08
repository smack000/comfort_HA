# Changelog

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

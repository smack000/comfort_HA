from dataclasses import dataclass
from datetime import timedelta
from typing import Any
import asyncio
import logging
import math

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudConnectionError
from .const import DOMAIN, DEFAULT_SCAN_INTERVAL, LOG_VERSION


class _VersionedLogger(logging.LoggerAdapter):
    """Logger adapter that prepends the log version to every message."""

    def process(self, msg, kwargs):
        return f"[v{LOG_VERSION}] {msg}", kwargs


_LOGGER = _VersionedLogger(logging.getLogger(__name__))

# The cloud briefly serves a placeholder record while an adapter reconnects:
# operationMode / fanSpeed / airDirection are the literal string "unset" and
# roomTemp is 0. Seen at Austin 2026-11-28 18:03 CT on two units for one poll.
PLACEHOLDER_VALUE = "unset"
PLACEHOLDER_KEYS = ("operationMode", "fanSpeed", "airDirection")

_NOT_GIVEN: Any = object()

# A command the cloud accepted is shown until a report shows it, or until this
# long after the unit's newest command was accepted; then the unit is read
# again. A command not sent yet is never dropped by the window. The cloud
# reports a command a poll or more after accepting it.
PENDING_WINDOW = 300
# Sends to one unit are at least this far apart: rapid commands may be dropped or
# applied out of order by the cloud.
MIN_SEND_GAP = 5.0
# Setpoints are stored at 0.5 C steps; a report within this shows the command.
SETPOINT_TOLERANCE = 0.26
AUTO_MODES = ("auto", "autoCool", "autoHeat")

QUEUED = "queued"
IN_FLIGHT = "in_flight"
SENT = "sent"
FAILED = "failed"


@dataclass(eq=False)
class PendingCommand:
    """One call's commands for one unit. Compared by identity."""

    commands: dict[str, Any]
    created: float
    state: str = QUEUED
    error: BaseException | None = None
    # The caller was cancelled while another caller's send carried this command.
    abandoned: bool = False

    def apply(self, record: dict[str, Any]) -> None:
        """Change a report to show these commands done."""
        record.update(self.commands)
        mode = self.commands.get("operationMode")
        if mode is not None and "power" not in self.commands:
            # The cloud reports off as power 0; any other mode means on.
            record["power"] = 0 if mode == "off" else 1

    def shown_by(self, report: dict[str, Any], keys: set[str] | None = None) -> bool:
        """Whether a report shows these commands done (only `keys`, if given)."""
        for key, value in self.commands.items():
            if keys is not None and key not in keys:
                continue
            reported = report.get(key)
            if key == "operationMode":
                if value == "off":
                    if report.get("power") != 0 and reported != "off":
                        return False
                elif value == "auto":
                    if reported not in AUTO_MODES or report.get("power") == 0:
                        return False
                elif reported != value or report.get("power") == 0:
                    return False
            elif isinstance(value, (int, float)) and isinstance(reported, (int, float)):
                if abs(float(value) - float(reported)) > SETPOINT_TOLERANCE:
                    return False
            elif reported != value:
                return False
        return True


def _own_keys(command: PendingCommand, later: list[PendingCommand]) -> set[str]:
    """The keys of a command that no later accepted command sets again.

    Only these can show in a report: a value set again later is never shown
    and may never be reported (73 F while the card was dragged on to 74 F), so
    it must not hold the commands behind it.
    """
    keys = set(command.commands)
    for newer in later:
        if newer.state == SENT:
            keys -= set(newer.commands)
    return keys


class KumoCloudDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Kumo Cloud data."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: KumoCloudAPI,
        site_id: str,
        config_entry: Any = _NOT_GIVEN,
    ) -> None:
        """Initialize the coordinator.

        Pass the config entry explicitly; Home Assistant otherwise finds it
        through a context variable, which only works during entry setup.
        """
        kwargs: dict[str, Any] = {}
        if config_entry is not _NOT_GIVEN:
            kwargs["config_entry"] = config_entry
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            **kwargs,
        )
        self.api = api
        self.site_id = site_id
        self.zones: list[dict[str, Any]] = []
        self.devices: dict[str, dict[str, Any]] = {}
        self.device_profiles: dict[str, list[dict[str, Any]]] = {}
        self.wireless_sensors: dict[str, dict[str, Any]] = {}
        self.device_statuses: dict[str, dict[str, Any]] = {}
        self.zone_notifications: dict[str, dict[str, Any]] = {}

        # Commands per unit, oldest first, until a report shows them. Shown over
        # self.devices, which holds only what the cloud reported.
        self.pending: dict[str, list[PendingCommand]] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._last_send: dict[str, float] = {}
        self._windows: dict[str, CALLBACK_TYPE] = {}
        self._shut_down = False

    # ---- pending commands ---------------------------------------------------

    def device_state(self, device_serial: str) -> dict[str, Any]:
        """The unit's newest report with its pending commands applied, oldest first."""
        record = dict(self.devices.get(device_serial, {}))
        if not record:
            return record
        for command in self.pending.get(device_serial, []):
            command.apply(record)
        return record

    @callback
    def _note_report(self, device_serial: str, report: dict[str, Any]) -> None:
        """Keep a report as soon as it is read, and clear the commands it shows.

        Only the leading commands, and only ones the cloud accepted: a report from
        before set-A-then-set-B may show neither, and must not clear B. Entities
        read self.devices at once, so they never see a command cleared against a
        report that is not there yet.
        """
        self.devices[device_serial] = report
        queue = self.pending.get(device_serial)
        while queue and queue[0].state == SENT and queue[0].shown_by(
            report, _own_keys(queue[0], queue[1:])
        ):
            queue.pop(0)
        if not queue:
            self._reschedule_window(device_serial)

    @callback
    def _remove_pending(self, device_serial: str, command: PendingCommand) -> None:
        queue = self.pending.get(device_serial, [])
        queue[:] = [c for c in queue if c is not command]
        self._reschedule_window(device_serial)

    @callback
    def _reschedule_window(self, device_serial: str) -> None:
        """The window ends PENDING_WINDOW after the newest accepted command."""
        if cancel := self._windows.pop(device_serial, None):
            cancel()
        queue = self.pending.get(device_serial)
        if not queue:
            self.pending.pop(device_serial, None)
            return
        # Only accepted commands: an unsent one has no window yet (it gets one
        # when the cloud accepts it). Counting it re-armed a window that had
        # already ended, and the unit was read back to back while a slow send
        # was out.
        sent = [c for c in queue if c.state == SENT]
        if self._shut_down or not sent:
            return
        newest = max(c.created for c in sent)
        delay = max(newest + PENDING_WINDOW - self.hass.loop.time(), 0)

        @callback
        def _expire(_now: Any) -> None:
            self._windows.pop(device_serial, None)
            # Commands not sent yet belong to a running call, which removes them
            # itself if they are never sent.
            expired = [c for c in self.pending.get(device_serial, []) if c.state == SENT]
            self.hass.async_create_background_task(
                self._end_window(device_serial, expired),
                f"kumo_cloud window refresh {device_serial}",
            )

        self._windows[device_serial] = async_call_later(self.hass, delay, _expire)

    async def _end_window(self, device_serial: str, expired: list[PendingCommand]) -> None:
        """Read the unit, then drop the expired commands its report did not show.

        Read first: dropping first published the report from before the command
        for a moment, and an automation watching the entity saw a change that
        never happened when the new report then showed the command done.
        """
        await self.async_refresh()
        queue = self.pending.get(device_serial, [])
        queue[:] = [c for c in queue if not any(c is e for e in expired)]
        self._reschedule_window(device_serial)
        self.async_update_listeners()

    async def async_send(self, device_serial: str, commands: dict[str, Any]) -> None:
        """Send one call's commands to a unit, after the calls before it.

        The commands show at once. Sends to a unit go one at a time, at least
        MIN_SEND_GAP apart; commands queued behind a send go out together in the
        next one (last write wins per key). Each caller gets its own result: a
        refused send raises in every call whose commands it carried, and a caller
        that is cancelled takes no other caller's commands with it.
        """
        entry = PendingCommand(dict(commands), self.hass.loop.time())
        try:
            self.pending.setdefault(device_serial, []).append(entry)
            self._reschedule_window(device_serial)
            self.async_update_listeners()
            async with self._send_locks.setdefault(device_serial, asyncio.Lock()):
                if entry.state == QUEUED:
                    await self._send_queued(device_serial, entry)
        except BaseException:
            if entry.state in (QUEUED, FAILED):
                self._remove_pending(device_serial, entry)
            elif entry.state == IN_FLIGHT:
                # Another caller's send carries it; if that send is cancelled
                # too, nobody is left to send it again.
                entry.abandoned = True
            # A cancelled refresh does not tell the entities; tell them here.
            self.async_update_listeners()
            raise
        if entry.error is not None:
            raise entry.error

    async def _send_queued(self, device_serial: str, owner: PendingCommand) -> None:
        """Send every queued command of the unit as one batch. Caller holds the lock."""
        loop = self.hass.loop
        wait = self._last_send.get(device_serial, -math.inf) + MIN_SEND_GAP - loop.time()
        if wait > 0:
            _LOGGER.debug("Rate limiting device %s: waiting %.1fs", device_serial, wait)
            await asyncio.sleep(wait)
        batch = [c for c in self.pending.get(device_serial, []) if c.state == QUEUED]
        to_send: dict[str, Any] = {}
        for command in batch:
            to_send.update(command.commands)
            command.state = IN_FLIGHT
        try:
            response = await self._send_with_reauth(device_serial, to_send)
        except Exception as err:
            _LOGGER.error("Failed to send command to device %s: %s", device_serial, err)
            for command in batch:
                command.state = FAILED
                command.error = err
                self._remove_pending(device_serial, command)
            self.async_update_listeners()
            return
        except BaseException:
            # Cancelled while the request was out: it may have arrived. The
            # owner's command is kept as sent, with a fresh window; the others go
            # back to the queue for their own callers to send, unless their
            # callers are gone too.
            for command in batch:
                if command is owner:
                    command.state = SENT
                    command.created = loop.time()
                elif command.abandoned:
                    self._remove_pending(device_serial, command)
                else:
                    command.state = QUEUED
            self._reschedule_window(device_serial)
            raise
        finally:
            self._last_send[device_serial] = loop.time()
        _LOGGER.debug(
            "Sent command to device %s: %s, Response: %s", device_serial, to_send, response
        )
        # The window runs from when the cloud accepted the commands, not from
        # when they were asked for: a command that waited behind the rate limit
        # or a slow send must still get the whole window to be reported.
        accepted = loop.time()
        for command in batch:
            command.state = SENT
            command.created = accepted
        self._reschedule_window(device_serial)
        # Wait a moment for the command to be processed, then read the unit,
        # unless a newer command is already waiting to go out.
        await asyncio.sleep(1)
        if not any(c.state == QUEUED for c in self.pending.get(device_serial, [])):
            await self.async_refresh_device(device_serial)

    async def _send_with_reauth(self, device_serial: str, commands: dict[str, Any]) -> Any:
        """Send, logging in again once if the cloud answers 401."""
        try:
            return await self.api.send_command(device_serial, commands)
        except KumoCloudAuthError as err:
            _LOGGER.debug("Command rejected (%s); re-authenticating", err)
        await self._reauthenticate()
        return await self.api.send_command(device_serial, commands)

    async def async_shutdown(self) -> None:
        """Cancel the pending-command windows."""
        self._shut_down = True
        for cancel in self._windows.values():
            cancel()
        self._windows = {}
        await super().async_shutdown()

    def _fill_placeholders(
        self,
        device_serial: str,
        device_detail: dict[str, Any],
        previous: dict[str, Any],
    ) -> dict[str, Any]:
        """Replace the cloud's "unset" placeholder values with the last real ones.

        Taken at face value a placeholder record made the climate entity
        report hvac mode `off` and 0 C (32 F) for one poll, which looks like a
        real mode change to any automation watching the entity. Each
        placeholder field falls back to the value from the previous poll, or
        to None (unknown) when there is none.
        """
        placeholder_keys = [
            key for key in PLACEHOLDER_KEYS if device_detail.get(key) == PLACEHOLDER_VALUE
        ]
        if not placeholder_keys:
            return device_detail

        filled = dict(device_detail)
        for key in placeholder_keys:
            previous_value = previous.get(key)
            filled[key] = None if previous_value == PLACEHOLDER_VALUE else previous_value

        if "operationMode" in placeholder_keys:
            # The whole record is a placeholder; its roomTemp of 0 is not a reading.
            filled["roomTemp"] = previous.get("roomTemp")

        # A whole placeholder record is worth a warning; a single field that
        # is unset on its own may simply be a feature the unit lacks.
        log = _LOGGER.warning if "operationMode" in placeholder_keys else _LOGGER.debug
        log(
            "Cloud returned placeholder values for %s (%s unset); "
            "keeping the previous values for this poll",
            device_serial,
            ", ".join(placeholder_keys),
        )
        return filled

    async def _reauthenticate(self) -> None:
        """Get a working access token after the API answered 401.

        Tries the refresh token first. If the cloud rejects that too, logs in
        again with the stored credentials. Raises KumoCloudAuthError only when
        the cloud rejects the credentials themselves. Holds the API's refresh
        lock, so a poll and a command that both got a 401 do not refresh at
        the same time and spend one refresh token twice.
        """
        async with self.api._refresh_lock:
            try:
                await self.api.refresh_access_token()
                return
            except KumoCloudAuthError as err:
                _LOGGER.debug("Token refresh rejected (%s); logging in again", err)

            entry = self.config_entry
            username = entry.data.get(CONF_USERNAME) if entry else None
            password = entry.data.get(CONF_PASSWORD) if entry else None
            if not username or not password:
                raise KumoCloudAuthError("Refresh token rejected and no stored credentials")
            await self.api.login(username, password)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Kumo Cloud, re-authenticating once on a 401.

        The retry is a single explicit second attempt. It used to be a
        recursive call, which had no limit if the cloud kept answering 401
        after a successful refresh, and it never fell back to a fresh login,
        so a rejected refresh token left the integration failing until Home
        Assistant was restarted.
        """
        try:
            try:
                return await self._fetch_all()
            except KumoCloudAuthError as err:
                _LOGGER.debug("Request rejected (%s); re-authenticating", err)

            try:
                await self._reauthenticate()
            except KumoCloudAuthError as err:
                # The stored credentials themselves were rejected: ask the
                # user for new ones instead of failing every minute.
                raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err

            try:
                return await self._fetch_all()
            except KumoCloudAuthError as err:
                raise UpdateFailed(
                    f"Still rejected after re-authenticating: {err}"
                ) from err

        except (ConfigEntryAuthFailed, UpdateFailed):
            raise
        except KumoCloudConnectionError as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _fetch_all(self) -> dict[str, Any]:
        """Fetch zones and per-device data from Kumo Cloud.

        Two API endpoints provide device state. Understanding which fields come
        from each is important — they are NOT interchangeable:

        GET /sites/{site_id}/zones  →  zone["adapter"]  (coordinator.zones)
        ─────────────────────────────────────────────────────────────────────
        Adapter-ONLY fields (not present in device detail):
          hasSensor       — whether a wireless room sensor is paired
          hasMhk2         — whether an MHK2 wall controller is paired

        GET /devices/{serial}  →  coordinator.devices[serial]
        ─────────────────────────────────────────────────────────────────────
        Device-detail-ONLY fields (not present in adapter):
          fanSpeed        — current fan speed (e.g. "auto", "quiet", "low"…)
          airDirection    — current vane position (e.g. "horizontal", "auto"…)
          rssi            — WiFi signal strength
          serialNumber    — physical unit serial number
          modelNumber     — model string (e.g. "PVA-A18AA7")
          model           — nested object with brand, family, description, etc.
          displayConfig   — filter/defrost/hotAdjust/standby flags
          unusualFigures, twoFiguresCode, statusDisplay, runTest, etc.

        Fields present in BOTH (device detail is authoritative):
          roomTemp, spCool, spHeat, spAuto
          humidity
          power, operationMode, previousOperationMode
          scheduleOwner, scheduleHoldEndTime
          connected, isHeadless, isSimulator
          lastStatusChangeAt, updatedAt, createdAt, timeZone

        Freshness: device detail's `updatedAt` is consistently more recent than
        adapter's `updatedAt` for the same device, confirming it reflects the
        latest cloud state.  All climate/sensor state properties therefore read
        exclusively from coordinator.devices[serial].  The adapter is used only
        for zone-level metadata (hasSensor, connected as a fallback) and device
        discovery (deviceSerial, zone name).
        """
        # Get zones for the site
        zones = await self.api.get_zones(self.site_id)

        # Get device details for each zone
        devices = {}
        device_profiles = {}
        wireless_sensors = {}
        device_statuses = {}
        zone_notifications = {}

        for zone in zones:
            if "adapter" in zone and zone["adapter"]:
                device_serial = zone["adapter"]["deviceSerial"]
                zone_id = zone["id"]
                has_sensor = zone["adapter"].get("hasSensor", False)

                # Build task list — fetch device data, profile, status, and
                # notification preferences in parallel; add wireless sensor
                # only for zones that have one (hasSensor flag).
                task_keys = ["detail", "profile", "status", "notifications"]
                tasks = [
                    self.api.get_device_details(device_serial),
                    self.api.get_device_profile(device_serial),
                    self.api.get_device_status(device_serial),
                    self.api.get_zone_notification_preferences(zone_id),
                ]
                # Also fetch wireless sensor data if the zone has one
                if has_sensor:
                    task_keys.append("sensor")
                    tasks.append(self.api.get_wireless_sensor(device_serial))

                results = await asyncio.gather(*tasks, return_exceptions=True)

                result_map: dict[str, Any] = {}
                failed: set[str] = set()
                for key, result in zip(task_keys, results):
                    if isinstance(result, Exception):
                        _LOGGER.debug("Failed to fetch %s for %s: %s", key, device_serial, result)
                        result_map[key] = None
                        failed.add(key)
                    else:
                        result_map[key] = result

                # A failed side fetch keeps last poll's value, the same as
                # the device detail below. Otherwise one failed /profile
                # request removed heat_cool from hvac_modes and reset the
                # min/max setpoints for a minute, and the diagnostic sensors
                # dropped to unknown. A fetch that succeeded with "nothing
                # there" (404 -> None) is still taken as is.
                if "profile" in failed:
                    result_map["profile"] = self.device_profiles.get(device_serial)
                if "status" in failed:
                    result_map["status"] = self.device_statuses.get(device_serial)
                if "notifications" in failed:
                    result_map["notifications"] = self.zone_notifications.get(zone_id)
                if "sensor" in failed:
                    result_map["sensor"] = self.wireless_sensors.get(device_serial)

                device_detail = result_map.get("detail")
                if device_detail is None:
                    # GET /devices/{serial} failed (network error, timeout, or non-2xx
                    # response). Rather than overwriting self.devices[serial] with an
                    # empty dict — which would make the entity go unavailable for one
                    # full 60-second poll cycle — fall back to whatever we fetched
                    # successfully last time. Pending commands are still applied below,
                    # so any in-flight optimistic UI updates remain valid.
                    # On the very first poll this will be {} (no previous data), which
                    # correctly leaves the entity unavailable until a fetch succeeds.
                    previous = self.devices.get(device_serial, {})
                    device_detail = dict(previous)  # shallow copy; values are scalars
                    if previous:
                        _LOGGER.warning(
                            "Device details fetch failed for %s; retaining previous data",
                            device_serial,
                        )
                    else:
                        _LOGGER.warning(
                            "Device details fetch failed for %s; no previous data to fall back to",
                            device_serial,
                        )
                else:
                    device_detail = self._fill_placeholders(
                        device_serial, device_detail, self.devices.get(device_serial, {})
                    )

                # Kept at once, and the commands it shows are cleared.
                self._note_report(device_serial, device_detail)
                devices[device_serial] = device_detail
                device_profiles[device_serial] = result_map.get("profile") or []

                if result_map.get("status"):
                    device_statuses[device_serial] = result_map["status"]

                if result_map.get("notifications"):
                    zone_notifications[zone_id] = result_map["notifications"]

                if has_sensor and result_map.get("sensor"):
                    wireless_sensors[device_serial] = result_map["sensor"]

                _LOGGER.debug(
                    "Device details fetched for %s: roomTemp=%s, spHeat=%s, spCool=%s, "
                    "operationMode=%s, power=%s, fanSpeed=%s, airDirection=%s, humidity=%s",
                    device_serial,
                    device_detail.get("roomTemp"),
                    device_detail.get("spHeat"),
                    device_detail.get("spCool"),
                    device_detail.get("operationMode"),
                    device_detail.get("power"),
                    device_detail.get("fanSpeed"),
                    device_detail.get("airDirection"),
                    device_detail.get("humidity"),
                )

        # Store the data for access by entities
        self.zones = zones
        for gone in set(self.devices) - set(devices):
            del self.devices[gone]
            self.pending.pop(gone, None)
            self._reschedule_window(gone)
        self.device_profiles = device_profiles
        self.wireless_sensors = wireless_sensors
        self.device_statuses = device_statuses
        self.zone_notifications = zone_notifications

        return {
            "zones": zones,
            "devices": self.devices,
            "device_profiles": device_profiles,
            "wireless_sensors": wireless_sensors,
            "device_statuses": device_statuses,
            "zone_notifications": zone_notifications,
        }


    async def async_refresh_device(self, device_serial: str) -> None:
        """Refresh a specific device's data immediately."""
        try:
            # Get fresh device details
            device_detail = await self.api.get_device_details(device_serial)

            _LOGGER.debug(
                "Raw cloud data for %s (before pending commands): roomTemp=%s, spHeat=%s, spCool=%s, "
                "operationMode=%s, power=%s, fanSpeed=%s, airDirection=%s, humidity=%s",
                device_serial,
                device_detail.get("roomTemp"),
                device_detail.get("spHeat"),
                device_detail.get("spCool"),
                device_detail.get("operationMode"),
                device_detail.get("power"),
                device_detail.get("fanSpeed"),
                device_detail.get("airDirection"),
                device_detail.get("humidity"),
            )

            device_detail = self._fill_placeholders(
                device_serial, device_detail, self.devices.get(device_serial, {})
            )

            # Keep the report and clear the commands it shows.
            self._note_report(device_serial, device_detail)

            # Update the coordinator's data dict
            self.data = {
                "zones": self.zones,
                "devices": self.devices,
                "device_profiles": self.device_profiles,
                "wireless_sensors": self.wireless_sensors,
                "device_statuses": self.device_statuses,
                "zone_notifications": self.zone_notifications,
            }

            # Notify all listeners that data has been updated
            self.async_update_listeners()

            _LOGGER.debug("Refreshed device %s data", device_serial)

        except Exception as err:
            _LOGGER.warning("Failed to refresh device %s: %s", device_serial, err)

class KumoCloudDevice:
    """Representation of a Kumo Cloud device."""

    def __init__(
        self,
        coordinator: KumoCloudDataUpdateCoordinator,
        zone_id: str,
        device_serial: str,
    ) -> None:
        """Initialize the device."""
        self.coordinator = coordinator
        self.zone_id = zone_id
        self.device_serial = device_serial
        self._zone_data: dict[str, Any] | None = None
        self._device_data: dict[str, Any] | None = None
        self._profile_data: list[dict[str, Any]] | None = None

    @property
    def zone_data(self) -> dict[str, Any]:
        """Get the zone data."""
        # Always get fresh data from coordinator
        for zone in self.coordinator.zones:
            if zone["id"] == self.zone_id:
                return zone
        return {}

    @property
    def device_data(self) -> dict[str, Any]:
        """The unit's newest report with its pending commands applied."""
        return self.coordinator.device_state(self.device_serial)

    @property
    def profile_data(self) -> list[dict[str, Any]]:
        """Get the device profile data."""
        # Always get fresh data from coordinator
        return self.coordinator.device_profiles.get(self.device_serial, [])

    @property
    def has_wireless_sensor(self) -> bool:
        """Return True if this device has a wireless sensor attached."""
        zone = self.zone_data
        adapter = zone.get("adapter", {})
        return adapter.get("hasSensor", False)

    @property
    def wireless_sensor_data(self) -> dict[str, Any] | None:
        """Get the wireless sensor data (battery, temp, humidity, rssi)."""
        return self.coordinator.wireless_sensors.get(self.device_serial)

    @property
    def device_status_data(self) -> dict[str, Any] | None:
        """Get device status data (firmware, WiFi signal, router info)."""
        return self.coordinator.device_statuses.get(self.device_serial)

    @property
    def zone_notification_data(self) -> dict[str, Any] | None:
        """Get zone notification preferences (filter reminders, alert settings)."""
        return self.coordinator.zone_notifications.get(self.zone_id)

    @property
    def available(self) -> bool:
        """Return True if device is available."""
        adapter = self.zone_data.get("adapter", {})
        device_data = self.device_data

        # Check both adapter and device data for connection status
        adapter_connected = adapter.get("connected", False)
        device_connected = device_data.get("connected", adapter_connected)

        return device_connected

    @property
    def name(self) -> str:
        """Return the name of the device."""
        return self.zone_data.get("name", f"Zone {self.zone_id}")

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the device."""
        return f"{self.device_serial}_{self.zone_id}"

    async def send_command(self, commands: dict[str, Any]) -> None:
        """Send a command to the unit; see KumoCloudDataUpdateCoordinator.async_send."""
        await self.coordinator.async_send(self.device_serial, commands)

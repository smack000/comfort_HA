from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
import asyncio
import logging
import math

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import (
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
    KumoCloudError,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TELEMETRY_CLOCK_SKEW,
    DEVICE_TELEMETRY_MAX_AGE,
    DOMAIN,
    LOG_VERSION,
)

from .pending import (  # noqa: F401  (re-exported: tests import the states from here)
    IN_FLIGHT,
    QUEUED,
    SENT,
    PendingCommand,
    _own_keys,
)
from .reconnect import ReconnectGuard, describe

if TYPE_CHECKING:
    from .push import KumoCloudPush


class _VersionedLogger(logging.LoggerAdapter):
    """Logger adapter that prepends the log version to every message."""

    def process(self, msg, kwargs):
        return f"[v{LOG_VERSION}] {msg}", kwargs


_LOGGER = _VersionedLogger(logging.getLogger(__name__))

# The cloud briefly serves a placeholder record while an adapter reconnects:
# operationMode / fanSpeed / airDirection are the literal string "unset" and
# roomTemp is 0. Seen at Austin 2026-11-28 18:03 CT on two units for one poll.
# On 2026-12-18 the setpoints were null as well, for up to four polls.
PLACEHOLDER_VALUE = "unset"
PLACEHOLDER_KEYS = ("operationMode", "fanSpeed", "airDirection")
PLACEHOLDER_SETPOINTS = ("spCool", "spHeat", "spAuto")
# Command keys the reconnect guard remembers, by its names for them.
_GUARDED_KEYS = {"operationMode": "mode", "spHeat": "spHeat", "spCool": "spCool"}

# A command the cloud accepted is shown until a report shows it, or until this
# long after the cloud accepted that command; then the unit is read again. Each
# command has its own window: a later command does not extend an earlier one's.
# A command not sent yet is never dropped by the window. The cloud reports a
# command a poll or more after accepting it.
PENDING_WINDOW = 300
# Windows ending this close together end with one read. Sends to a unit are
# MIN_SEND_GAP apart, so a mode change and the setpoints sent after it end with
# one read, not two; a command's window ends at most this much early.
WINDOW_SLACK = 10.0
# Sends to one unit are at least this far apart: rapid commands may be dropped or
# applied out of order by the cloud.
MIN_SEND_GAP = 5.0


def _parse_updated_at(value: Any) -> datetime | None:
    """A device record's updatedAt as an aware datetime, or None if unusable."""
    if not isinstance(value, str):
        return None
    try:
        updated = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    if updated is None or updated.tzinfo is None:
        return None
    return updated


def _telemetry_recent(age: float | None) -> bool:
    """Whether a record this old shows the unit talking to the cloud."""
    return age is not None and -DEVICE_TELEMETRY_CLOCK_SKEW <= age <= DEVICE_TELEMETRY_MAX_AGE


# A status change moves updatedAt within milliseconds of lastStatusChangeAt
# (seen on reconnects at Austin 2026-12-18: 11 ms and 7 ms; inferred for
# disconnects); a report from the adapter comes later than this.
STATUS_CHANGE_GAP = 1.0


def _reporting_age(
    record: dict[str, Any], dropped: datetime | None, *, disconnected: bool = True
) -> float | None:
    """The age of a disconnected unit's record if it shows the unit reporting.

    Recent (DEVICE_TELEMETRY_MAX_AGE), and written after the disconnect: more
    than STATUS_CHANGE_GAP after the record's lastStatusChangeAt, and newer
    than `dropped`, the updatedAt the record had when the unit was first seen
    disconnected (a status push carries no lastStatusChangeAt). None otherwise.
    """
    updated = _parse_updated_at(record.get("updatedAt"))
    if updated is None:
        return None
    age = (dt_util.utcnow() - updated).total_seconds()
    if not _telemetry_recent(age):
        return None
    if not disconnected:
        return age  # Flag unknown, not False: recent is enough, as before.
    changed = _parse_updated_at(record.get("lastStatusChangeAt"))
    if changed is not None and (updated - changed).total_seconds() <= STATUS_CHANGE_GAP:
        return None
    if dropped is not None and updated <= dropped:
        return None
    return age


@dataclass(frozen=True)
class FieldStamp:
    """When a held device value was current.

    state is the cloud's updatedAt, which can trail a change by minutes.
    seen is when the value was observed: a push's send time (its arrival
    without one), or the moment a read started.

    Ported from JoeQuantum/comfort_HA e952cd2 (MIT), with the first rule added.
    """

    state: datetime | None
    seen: datetime

    def supersedes(self, held: FieldStamp) -> bool:
        """Whether a value stamped like this may replace the held one."""
        if (self.seen - held.seen).total_seconds() > PENDING_WINDOW:
            # Observed long after the held value: it wins whatever its
            # updatedAt. The cloud can roll a record back after a command a
            # stale adapter never took; without this every later read of the
            # rolled-back record would lose, and the entity would show the
            # never-applied values for good.
            return True
        if self.state and held.state and self.state != held.state:
            # Two versions of the device record: the later one wins,
            # whenever each was read or pushed.
            return self.state > held.state
        if self.state and self.state > held.seen:
            return True  # Written after the held value was observed.
        if held.state and held.state > self.seen:
            return False  # The held value was written after this one was seen.
        # Same record, or no record time to compare: the later observation wins.
        return self.seen >= held.seen


def _placeholder_keys(record: dict[str, Any]) -> set[str]:
    """The fields of a raw record that are cloud placeholders, not readings."""
    keys = {key for key in PLACEHOLDER_KEYS if record.get(key) == PLACEHOLDER_VALUE}
    if "operationMode" in keys:
        # The whole record is a placeholder; its roomTemp of 0 is not a reading,
        # nor is a null setpoint (kept, it showed the unit with no setpoints).
        keys.add("roomTemp")
        keys.update(
            key for key in PLACEHOLDER_SETPOINTS if key in record and record[key] is None
        )
    return keys


class KumoCloudDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Kumo Cloud data."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: KumoCloudAPI,
        site_id: str,
        config_entry: Any = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            config_entry=config_entry,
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

        # When each held device value was current; an older read or push never
        # replaces a newer value (FieldStamp).
        self._field_stamps: dict[str, dict[str, FieldStamp]] = {}
        # What reads alone showed, placeholders filled from earlier reads only:
        # a pushed value never confirms a command through a placeholder.
        self._last_read: dict[str, dict[str, Any]] = {}
        # Per unit: publishes the end of the recent-telemetry window, so a
        # disconnected unit goes unavailable even if no read succeeds.
        self._expiry_timers: dict[str, CALLBACK_TYPE] = {}
        # Cloud push, set by async_setup_entry once the platforms are up.
        self.push: KumoCloudPush | None = None
        # Per unit: what it is meant to be in, to put back after a cloud
        # reconnect changed it (reconnect.py). Tests replace the clock.
        self._guards: dict[str, ReconnectGuard] = {}
        self._guard_clock: Callable[[], float] = hass.loop.time
        # Per unit: the updatedAt its record had when it was first seen
        # disconnected (see _reporting_age), and its last connected flag.
        self._dropped_at: dict[str, datetime | None] = {}
        self._was_connected: dict[str, Any] = {}
        # True while a poll reads units against a zone list it has not kept
        # yet: their drop is tracked once the new list is in place.
        self._zones_stale = 0

    # ---- after a reconnect -------------------------------------------------

    @callback
    def _guard(
        self, device_serial: str, record: dict[str, Any], placeholder: bool
    ) -> None:
        """Watch a unit through a cloud reconnect; put it back if it changed.

        `record` is what the cloud sent (a raw read, or a push's applied
        fields with its updatedAt), before held values are kept over it.
        """
        guard = self._guards.setdefault(device_serial, ReconnectGuard())
        locked = {
            _GUARDED_KEYS[key]
            for command in self.pending.get(device_serial, [])
            for key in command.commands
            if key in _GUARDED_KEYS
        }
        # A connected=False record the unit wrote after the disconnect (the
        # availability test) is a real report: the cloud flags working units.
        reporting = False
        if record.get("connected") is False and record.get("updatedAt"):
            dropped = self._dropped_at.get(device_serial)
            if device_serial not in self._dropped_at and self._was_connected.get(
                device_serial
            ) not in (None, False):
                # This record is the drop itself (_track_drop will note it).
                dropped = _parse_updated_at(record.get("updatedAt"))
            reporting = (
                _reporting_age({**self.devices.get(device_serial, {}), **record}, dropped)
                is not None
            )
        step = guard.observe(
            record,
            placeholder=placeholder,
            updated_at=_parse_updated_at(record.get("updatedAt")),
            now=self._guard_clock(),
            locked=locked,
            reporting=reporting,
        )
        name = self._unit_name(device_serial)
        for note in step.notes:
            _LOGGER.debug("%s (%s): %s", name, device_serial, note)
        restore = step.restore
        if restore is None or self._shut_down:
            return
        _LOGGER.warning(
            "%s (%s) came back from a cloud reconnect in %s; before: %s. Sending %s",
            name, device_serial, describe(restore.shown), describe(restore.before),
            restore.payload,
        )
        # Started eagerly: the restore is queued, and shown as pending, before
        # the entities hear of the report it answers.
        task_name = f"kumo_cloud restore {device_serial}"
        coro = self._restore(device_serial, restore.payload)
        if self.config_entry is not None:
            # Cancelled when the entry unloads.
            self.config_entry.async_create_background_task(
                self.hass, coro, task_name, eager_start=True
            )
        else:
            self.hass.async_create_background_task(coro, task_name, eager_start=True)

    async def _restore(self, device_serial: str, payload: dict[str, Any]) -> None:
        try:
            await self.async_send(device_serial, payload)
        except Exception as err:  # noqa: BLE001  (a background task: log it)
            _LOGGER.warning(
                "Could not set %s (%s) back after the reconnect (%s): %s",
                self._unit_name(device_serial), device_serial, payload, err,
            )

    def _unit_name(self, device_serial: str) -> str:
        for zone in self.zones:
            if (zone.get("adapter") or {}).get("deviceSerial") == device_serial:
                return zone.get("name") or device_serial
        return device_serial

    # ---- availability -------------------------------------------------------

    @callback
    def _schedule_availability_expiry(self, device_serial: str) -> None:
        """Tell the entities when a disconnected unit's telemetry gets too old.

        KumoCloudDevice.available keeps a unit the cloud calls disconnected
        available while its record is recent. Nothing else runs when that
        window ends if the polls are failing, so a timer publishes it.
        """
        had_timer = False
        if cancel := self._expiry_timers.pop(device_serial, None):
            cancel()
            had_timer = True
        record = self.devices.get(device_serial)
        connected = _record_connected(self, device_serial)
        if self._shut_down or not record or connected is True:
            return
        age = _reporting_age(
            record, self._dropped_at.get(device_serial), disconnected=connected is False
        )
        if age is None:
            if had_timer:
                # The window ended before its timer fired: publish it now,
                # not when a poll still reading other units finishes.
                self.async_update_listeners()
            return

        @callback
        def _expired(_now: Any) -> None:
            self._expiry_timers.pop(device_serial, None)
            self.async_update_listeners()

        # A second late, so the check at that moment sees the window over.
        self._expiry_timers[device_serial] = async_call_later(
            self.hass, DEVICE_TELEMETRY_MAX_AGE - age + 1, _expired
        )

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
        """Keep a report at once. It clears no command: only _take_read does."""
        self.devices[device_serial] = report
        self._track_drop(device_serial)
        self._schedule_availability_expiry(device_serial)

    @callback
    def _track_drop(self, device_serial: str) -> None:
        """Note when the unit is first seen disconnected (see _reporting_age).

        By the flag the entities use: the device record's, else the adapter's,
        which a poll changes with the zone list.
        """
        report = self.devices.get(device_serial) or {}
        if self._zones_stale and report.get("connected") is None:
            return  # The adapter's flag: tracked when the poll keeps its zones.
        connected = _record_connected(self, device_serial)
        was = self._was_connected.get(device_serial)
        if report:  # An empty record (no read yet) shows nothing about the unit.
            self._was_connected[device_serial] = connected
        if connected is not False:
            self._dropped_at.pop(device_serial, None)
        elif was is not None and was is not False:
            # Just seen to drop: its record from now on must be newer than this
            # to show it reporting.
            self._dropped_at[device_serial] = _parse_updated_at(report.get("updatedAt"))

    @callback
    def _clear_shown(
        self,
        device_serial: str,
        shown: dict[str, Any],
        report: dict[str, Any],
        read_from: float,
    ) -> None:
        """Clear the leading accepted commands a successful read shows.

        `shown` is what the read itself returned (placeholders filled), before
        held values that may have come from a push were kept over it in
        `report`, the record now in self.devices. Only a read clears commands,
        as in v1.3.3: a push, a failed read or a held value never does.
        Otherwise the next lagging read could bring the old value back with
        nothing pending to cover it. `read_from` is when the read was started
        (loop time): it cannot show a command the cloud accepted after that.

        Only the leading commands, and only ones the cloud accepted: a report from
        before set-A-then-set-B may show neither, and must not clear B.

        A command whose window has ended (window_over_at) is dropped by the first
        successful read started after that, shown or not, in the same step as the
        commands behind it that the read shows: dropped later, it could show its
        value again for a moment. A read started before the window ended may
        hold the value from before the command. _end_window still drops it if
        no read succeeds.
        """
        queue = self.pending.get(device_serial, [])
        cleared = False
        # Not a command accepted after the read started: it cannot show it.
        while queue and queue[0].state == SENT and queue[0].accepted_at <= read_from:
            command = queue[0]
            keys = _own_keys(command, queue[1:])
            # The read must show it, and so must the record kept: a newer held
            # value the read lost to would otherwise appear with nothing
            # pending over it (v1.3.3 kept and checked one and the same record).
            ended = (
                command.window_over_at is not None
                and read_from >= command.window_over_at
            )
            if not (
                ended
                or (command.shown_by(shown, keys) and command.shown_by(report, keys))
            ):
                break
            queue.pop(0)
            cleared = True
        if cleared:
            # The timer may have been armed for the head that went.
            self._reschedule_window(device_serial)

    @callback
    def _drop_pending(self, device_serial: str, commands: list[PendingCommand]) -> None:
        """Take commands off the unit's queue (PendingCommand compares by identity)."""
        queue = self.pending.get(device_serial, [])
        queue[:] = [c for c in queue if c not in commands]
        self._reschedule_window(device_serial)

    @callback
    def _reschedule_window(self, device_serial: str) -> None:
        """Arm the timer for the unit's earliest window still running.

        Each command's window ends PENDING_WINDOW after the cloud accepted it.
        """
        if cancel := self._windows.pop(device_serial, None):
            cancel()
        queue = self.pending.get(device_serial)
        if not queue:
            self.pending.pop(device_serial, None)
            return
        # Only accepted commands: an unsent one has no window yet (it gets one
        # when the cloud accepts it). Nor ones whose window already ended: their
        # read is out, and re-arming for them would start a second read.
        sent = [c for c in queue if c.state == SENT and c.window_over_at is None]
        if self._shut_down or not sent:
            return
        oldest = min(c.accepted_at for c in sent)
        delay = max(oldest + PENDING_WINDOW - self.hass.loop.time(), 0)

        @callback
        def _expire(_now: Any) -> None:
            self._windows.pop(device_serial, None)
            # Only commands whose own window has ended (or ends within the
            # slack, which also covers the timer firing a little early).
            # Commands not sent yet belong to a running call, which removes them
            # itself if they are never sent; ended ones have a read out.
            end = self.hass.loop.time() + WINDOW_SLACK
            expired = [
                c
                for c in self.pending.get(device_serial, [])
                if c.state == SENT
                and c.window_over_at is None
                and c.accepted_at + PENDING_WINDOW <= end
            ]
            if not expired:
                self._reschedule_window(device_serial)
                return
            for command in expired:
                command.window_over_at = self.hass.loop.time()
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
        Dropped even if the read raises or is cancelled: their window is marked
        over, so no later window would ever drop them. The read also
        clears the commands behind them that it shows (see _clear_shown).
        """
        try:
            await self.async_refresh()
        finally:
            self._drop_pending(device_serial, expired)
            self.async_update_listeners()

    async def async_send(self, device_serial: str, commands: dict[str, Any]) -> None:
        """Send one call's commands to a unit, after the calls before it.

        The commands show at once. Sends to a unit go one at a time, at least
        MIN_SEND_GAP apart; commands queued behind a send go out together in the
        next one (last write wins per key). Each caller gets its own result: a
        refused send raises in every call whose commands it carried, and a caller
        that is cancelled takes no other caller's commands with it.
        """
        entry = PendingCommand(dict(commands))
        # What is sent now is what the unit is meant to be in: a reconnect puts
        # this back, not what the unit was in before it.
        if note := self._guards.setdefault(device_serial, ReconnectGuard()).commanded(
            commands
        ):
            _LOGGER.debug("%s (%s): %s", self._unit_name(device_serial), device_serial, note)
        try:
            self.pending.setdefault(device_serial, []).append(entry)
            self._reschedule_window(device_serial)
            self.async_update_listeners()
            async with self._send_locks.setdefault(device_serial, asyncio.Lock()):
                if entry.state == QUEUED:
                    await self._send_queued(device_serial, entry)
        except BaseException:
            if entry.state == QUEUED:
                self._drop_pending(device_serial, [entry])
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
        if owner not in batch:
            # A poll dropped the unit's queue during the wait (the unit left the
            # account, perhaps to come back): the command went with it. Sending
            # would send nothing, or another call's commands, and report success.
            raise KumoCloudError(
                f"Unit {device_serial} was dropped from the account while the command waited"
            )
        to_send: dict[str, Any] = {}
        for command in batch:
            to_send.update(command.commands)
            command.state = IN_FLIGHT
        try:
            response = await self._send_with_reauth(device_serial, to_send)
        except Exception as err:
            _LOGGER.error("Failed to send command to device %s: %s", device_serial, err)
            for command in batch:
                command.error = err
            self._drop_pending(device_serial, batch)
            self.async_update_listeners()
            return
        except BaseException:
            # Cancelled while the request was out: it may have arrived. The
            # owner's command is kept as sent, with a fresh window and with the
            # values the request carried for its keys: another caller's newer
            # value for one of them is what went out, and what a read can show.
            # The others go back to the queue for their own callers to send,
            # unless their callers are gone too.
            for command in batch:
                command.state = QUEUED
            owner.commands = {key: to_send[key] for key in owner.commands}
            owner.accept(loop.time())
            self._drop_pending(device_serial, [c for c in batch if c.abandoned])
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
            command.accept(accepted)
        self._reschedule_window(device_serial)
        # Wait a moment for the command to be processed, then read the unit,
        # unless a newer command is already waiting to go out.
        await asyncio.sleep(1)
        if not any(c.state == QUEUED for c in self.pending.get(device_serial, [])):
            await self.async_refresh_device(device_serial)

    async def _send_with_reauth(self, device_serial: str, commands: dict[str, Any]) -> Any:
        """Send, and once more after getting a new token if the cloud answers 401.

        The new token comes from the refresh token, or from a new login if the
        cloud refuses that too (_reauthenticate).
        """
        try:
            return await self.api.send_command(device_serial, commands)
        except KumoCloudAuthError as err:
            _LOGGER.debug("Command rejected (%s); re-authenticating", err)
        await self._reauthenticate()
        return await self.api.send_command(device_serial, commands)

    async def async_shutdown(self) -> None:
        """Cancel the pending-command windows and the availability timers."""
        self._shut_down = True
        for cancel in self._windows.values():
            cancel()
        self._windows = {}
        for cancel in self._expiry_timers.values():
            cancel()
        self._expiry_timers = {}
        await super().async_shutdown()

    def _take_read(
        self,
        device_serial: str,
        raw: dict[str, Any],
        started: datetime,
        read_from: float,
    ) -> dict[str, Any]:
        """Keep a successful read and clear what it shows; returns the record kept.

        The cloud's "unset" placeholder fields are not readings: taken at face
        value they made the climate entity report hvac mode `off` and 0 C
        (32 F) for one poll, which looks like a real mode change to any
        automation watching the entity. The record kept takes the held values
        for them (None, unknown, when there are none). What the read shows,
        for clearing commands, takes them from earlier reads only, as v1.3.3
        did: a held value may have been pushed, and must not confirm a command
        that a lagging read could then undo.
        """
        placeholders = _placeholder_keys(raw)
        if placeholders:
            # A whole placeholder record is worth a warning; a single field that
            # is unset on its own may simply be a feature the unit lacks.
            log = _LOGGER.warning if "operationMode" in placeholders else _LOGGER.debug
            log(
                "Cloud returned placeholder values for %s (%s unset); "
                "keeping the previous values for this poll",
                device_serial,
                ", ".join(key for key in PLACEHOLDER_KEYS if key in placeholders),
            )
        held = self.devices.get(device_serial, {})
        earlier = self._last_read.get(device_serial, {})
        filled = {**raw, **{key: held.get(key) for key in placeholders}}
        # A placeholder's null setpoints stay null in what the read shows: an
        # earlier read's setpoint must not confirm a setpoint command now.
        shown = {
            **raw,
            **{
                key: earlier.get(key)
                for key in placeholders
                if key not in PLACEHOLDER_SETPOINTS
            },
        }
        kept = self._accept_read(device_serial, filled, started, placeholders)
        # The guard takes the fields the read won, as the cloud sent them, with
        # the read's own stamp (the guard orders by it): a field a newer push
        # beat is not the read's to report. A read that a newer drop or
        # reconnect beat was out across it, and is not shown to the guard.
        if "connected" not in raw or kept.get("connected") == raw["connected"]:
            observed = {
                key: value
                for key, value in raw.items()
                if key in placeholders or key == "updatedAt" or kept.get(key) == value
            }
            # Before the report is kept: a restore is queued, and shown, first.
            self._guard(device_serial, observed, "operationMode" in placeholders)
        self._remember_read(device_serial, shown, kept)
        # Kept first: entities read self.devices at once, so they never see a
        # command cleared against a report that is not there yet.
        self._note_report(device_serial, kept)
        self._clear_shown(device_serial, shown, kept, read_from)
        return kept

    def _remember_read(
        self, device_serial: str, shown: dict[str, Any], kept: dict[str, Any]
    ) -> None:
        """Keep, for later placeholder fills, each field the read won.

        A field _accept_read kept a newer value for is stale: remembering it
        could later confirm a command that the newest read contradicts.
        """
        won = {key: value for key, value in shown.items() if kept.get(key) == value}
        self._last_read[device_serial] = {
            **self._last_read.get(device_serial, {}),
            **won,
        }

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

    async def async_refresh_token_if_current(self, generation: int) -> bool:
        """Refresh the access token unless it changed since `generation`.

        For the cloud push, whose socket was refused with that token. Only a
        refresh: logging in again with the stored password is left to the
        poll, which also starts Home Assistant's re-authentication.

        Returns whether this call refreshed it.
        """
        async with self.api._refresh_lock:
            if self.api.token_generation != generation:
                return False
            await self.api.refresh_access_token()
            return True

    def _accept_read(
        self,
        device_serial: str,
        device_detail: dict[str, Any],
        started: datetime,
        placeholders: set[str],
    ) -> dict[str, Any]:
        """Keep each held value that is newer than the read's.

        `placeholders` are fields the read did not really carry (cloud
        placeholders, already filled with the held values): they keep their
        held stamps.
        """
        if not device_detail:
            return device_detail
        stamp = FieldStamp(_parse_updated_at(device_detail.get("updatedAt")), started)
        current = self.devices.get(device_serial, {})
        held = self._field_stamps.get(device_serial, {})
        merged = dict(device_detail)
        stamps: dict[str, FieldStamp] = {}
        for field in merged:
            previous = held.get(field)
            if field in placeholders:
                if previous is not None:
                    stamps[field] = previous
            elif previous and field in current and not stamp.supersedes(previous):
                merged[field] = current[field]
                stamps[field] = previous
            else:
                stamps[field] = stamp
        self._field_stamps[device_serial] = stamps
        return merged

    def _publish(self) -> None:
        """Refresh self.data from the held state and tell the entities.

        Never async_set_updated_data: that reschedules the poll, and a push
        must never postpone the poll that is its fallback.
        """
        self.data = {
            "zones": self.zones,
            "devices": self.devices,
            "device_profiles": self.device_profiles,
            "wireless_sensors": self.wireless_sensors,
            "device_statuses": self.device_statuses,
            "zone_notifications": self.zone_notifications,
        }
        self.async_update_listeners()

    @callback
    def apply_push_update(
        self,
        device_serial: str,
        changes: dict[str, Any],
        sent_at: datetime | None = None,
    ) -> bool:
        """Merge pushed device values into the last read record.

        Needs a successful read first. Placeholder fields are dropped (they
        keep their values and stamps), and so is each field whose held value
        is newer than the push. Returns whether anything was applied.
        """
        current = self.devices.get(device_serial)
        if not current or not changes:
            return False
        placeholders = _placeholder_keys(changes)
        changes = {k: v for k, v in changes.items() if k not in placeholders}
        pushed_at = changes.get("updatedAt")
        if placeholders:
            _LOGGER.debug(
                "Ignoring pushed placeholder %s for %s", sorted(placeholders), device_serial
            )
        now = dt_util.utcnow()
        # The send time is the cloud's clock; never let it run ahead of ours.
        seen = min(sent_at, now) if sent_at is not None else now
        stamp = FieldStamp(_parse_updated_at(changes.get("updatedAt")), seen)
        held = self._field_stamps.setdefault(device_serial, {})
        stale = [f for f in changes if f in held and not stamp.supersedes(held[f])]
        if stale:
            _LOGGER.debug("Ignoring stale pushed %s for %s", sorted(stale), device_serial)
            changes = {f: v for f, v in changes.items() if f not in stale}
        # The guard orders records by updatedAt itself: give it the push's own.
        # A push that lost every field is not a report; a whole placeholder
        # is a sign even then.
        observed = dict(changes)
        if pushed_at is not None:
            observed["updatedAt"] = pushed_at
        if changes or "operationMode" in placeholders:
            self._guard(device_serial, observed, "operationMode" in placeholders)
        if not changes:
            return False
        # A read already in flight compares its own stamp with these.
        for field in changes:
            held[field] = stamp
        # Never clears a command: only a read does (see _clear_shown).
        self._note_report(device_serial, {**current, **changes})
        self._publish()
        return True

    def _zone_has(self, device_serial: str) -> bool:
        """Whether the unit is in the last zone list."""
        return any(
            (zone.get("adapter") or {}).get("deviceSerial") == device_serial
            for zone in self.zones
        )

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
        zones = await self.api.get_zones(self.site_id)
        # Until the poll keeps the new zone list, a unit that takes the
        # adapter's flag is read against the old one: its drop is tracked
        # after, however the poll ends (polls can overlap: a count).
        self._zones_stale += 1
        try:
            return await self._fetch_devices(zones)
        finally:
            self._zones_stale -= 1
            if not self._zones_stale:
                for serial in list(self.devices):
                    self._track_drop(serial)
                    self._schedule_availability_expiry(serial)

    async def _fetch_devices(self, zones: list[dict[str, Any]]) -> dict[str, Any]:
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
                # Before the request: a value pushed while it is out is newer.
                started = dt_util.utcnow()
                read_from = self.hass.loop.time()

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

                # A failed side fetch keeps last poll's value, the same as
                # the device detail below. Otherwise one failed /profile
                # request removed heat_cool from hvac_modes and reset the
                # min/max setpoints for a minute, and the diagnostic sensors
                # dropped to unknown. A fetch that succeeded with "nothing
                # there" (404 -> None) is still taken as is.
                previous = {
                    "profile": self.device_profiles.get(device_serial),
                    "status": self.device_statuses.get(device_serial),
                    "notifications": self.zone_notifications.get(zone_id),
                    "sensor": self.wireless_sensors.get(device_serial),
                }
                result_map: dict[str, Any] = {}
                for key, result in zip(task_keys, results):
                    if isinstance(result, Exception):
                        _LOGGER.debug("Failed to fetch %s for %s: %s", key, device_serial, result)
                        result = previous.get(key)
                    result_map[key] = result

                device_detail = result_map.get("detail")
                if device_detail is None:
                    # GET /devices/{serial} failed (network error, timeout, or non-2xx
                    # response). Rather than overwriting self.devices[serial] with an
                    # empty dict — which would make the entity go unavailable for one
                    # full 60-second poll cycle — fall back to whatever we fetched
                    # successfully last time. Pending commands still show over it
                    # (device_state applies them), so the UI keeps them.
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
                    # Nothing was read: kept at once, but it clears no command.
                    self._note_report(device_serial, device_detail)
                else:
                    device_detail = self._take_read(
                        device_serial, device_detail, started, read_from
                    )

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
                    "operationMode=%s, power=%s, fanSpeed=%s, airDirection=%s, humidity=%s, "
                    "connected=%s, updatedAt=%s",
                    device_serial,
                    device_detail.get("roomTemp"),
                    device_detail.get("spHeat"),
                    device_detail.get("spCool"),
                    device_detail.get("operationMode"),
                    device_detail.get("power"),
                    device_detail.get("fanSpeed"),
                    device_detail.get("airDirection"),
                    device_detail.get("humidity"),
                    device_detail.get("connected"),
                    device_detail.get("updatedAt"),
                )

        # Store the data for access by entities
        self.zones = zones
        for gone in set(self.devices) - set(devices):
            del self.devices[gone]
            self.pending.pop(gone, None)
            self._reschedule_window(gone)
            self._field_stamps.pop(gone, None)
            self._last_read.pop(gone, None)
            self._guards.pop(gone, None)
            self._dropped_at.pop(gone, None)
            self._was_connected.pop(gone, None)
            if cancel := self._expiry_timers.pop(gone, None):
                cancel()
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
            # Before the request: a value pushed while it is out is newer.
            started = dt_util.utcnow()
            read_from = self.hass.loop.time()
            device_detail = await self.api.get_device_details(device_serial)
            if not self._zone_has(device_serial):
                # The unit left the zone list while the request was out; keeping
                # the answer would bring it back.
                _LOGGER.debug("Dropping read of removed device %s", device_serial)
                return

            _LOGGER.debug(
                "Raw cloud data for %s (before pending commands): roomTemp=%s, spHeat=%s, spCool=%s, "
                "operationMode=%s, power=%s, fanSpeed=%s, airDirection=%s, humidity=%s, "
                "connected=%s, updatedAt=%s",
                device_serial,
                device_detail.get("roomTemp"),
                device_detail.get("spHeat"),
                device_detail.get("spCool"),
                device_detail.get("operationMode"),
                device_detail.get("power"),
                device_detail.get("fanSpeed"),
                device_detail.get("airDirection"),
                device_detail.get("humidity"),
                device_detail.get("connected"),
                device_detail.get("updatedAt"),
            )

            self._take_read(device_serial, device_detail, started, read_from)

            self._publish()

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
        """Whether the unit is online.

        The cloud's connected flag (device record, else adapter), or, when it
        says disconnected, a device record that changed within
        DEVICE_TELEMETRY_MAX_AGE and after the disconnect (_reporting_age): the
        cloud can report connected=False for a working unit. Not gated on the
        last poll succeeding (see climate).

        updatedAt moves only when the adapter reports: a command changes the
        cloud record at once without touching it (seen live 2026-12-15), so a
        dead adapter's record ages past the limit.
        """
        connected = _record_connected(self.coordinator, self.device_serial, self.zone_data)
        if connected is True:
            return True
        return (
            _reporting_age(
                self.device_data,
                self.coordinator._dropped_at.get(self.device_serial),
                disconnected=connected is False,
            )
            is not None
        )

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


def _record_connected(
    coordinator: KumoCloudDataUpdateCoordinator,
    device_serial: str,
    zone: dict[str, Any] | None = None,
) -> Any:
    """The cloud's connected flag: the device record's, else the adapter's."""
    if zone is None:
        zone = next(
            (
                z
                for z in coordinator.zones
                if (z.get("adapter") or {}).get("deviceSerial") == device_serial
            ),
            {},
        )
    adapter_connected = (zone.get("adapter") or {}).get("connected", False)
    return coordinator.devices.get(device_serial, {}).get("connected", adapter_connected)

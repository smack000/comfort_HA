from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
import asyncio
import logging
import math
import time

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import (
    CommandSuperseded,
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
    KumoCloudError,
    KumoCloudRefusedError,
    KumoCloudUncertainError,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TELEMETRY_CLOCK_SKEW,
    DEVICE_TELEMETRY_MAX_AGE,
    DOMAIN,
    LOG_VERSION,
)

from .pending import (  # noqa: F401  (re-exported: tests import the states from here)
    AUTO_MODES,
    IN_FLIGHT,
    QUEUED,
    REFUSED,
    SENT,
    PendingCommand,
    _own_keys,
    Echo,
    apply_values,
    is_echo,
)
from .reconnect import ReconnectGuard, describe
from . import hold as hold_rule
from . import settle
from .hold import Hold
from .settle import UnitCheck, auto_setpoints, explicit_setpoints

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
# A command with none of these (fan, vane) never waits behind a held one.
_HOLD_KEYS = frozenset({"operationMode", "power", *settle.SETPOINTS})


_CHANGED_ELSEWHERE = (
    "Setpoints not sent: they were meant for heat_cool, and the unit was turned off or "
    "put in another mode"
)
_NOT_READ = (
    "Setpoints not sent: the unit left heat_cool, and could not be read to see whether "
    "someone changed it"
)
_TURNED_OFF = "Not sent: the unit was turned off elsewhere while this waited"
_GONE = "Not sent: the unit left the account, or the integration stopped"
_OFF_SINCE = "Not sent: the unit was turned off after this was asked for"
_SET_ELSEWHERE = "Setpoints not sent: they were changed on the unit elsewhere while they waited"
_REMOVED = "Device removed while command was waiting"

# What happens to the check when its repair does not go out (_RepairSuperseded.then).
_JUDGE_NOW = "judge now"  # A read just before the POST shows it no longer due.
_READ_FAILED = "read failed"  # That read failed: the check's own retries decide.
_INVALID = "invalid"  # It would leave the unit no valid range: the check ends.


class _RepairSuperseded(KumoCloudError):
    """A settle repair dropped before it went out: newer intent came first."""

    def __init__(
        self, message: str, then: str | None = None, read: _Read | None = None
    ) -> None:
        super().__init__(message)
        # None: the unit is judged again after BUSY_DELAY.
        self.then = then
        # _JUDGE_NOW: the read that stopped it, which the check judges at once.
        self.read = read


class _Gone(KumoCloudConnectionError):
    """A request's unit left the account (perhaps to come back under the same serial),
    or the integration is stopping, while it waited to go out. Raised by the last look
    before the POST; nothing else of the unit's is touched for it."""


@dataclass(frozen=True)
class _Read:
    """A read made for a request right before it goes (_read_for_a_range): what the
    cloud sent, and the record kept from it."""

    raw: dict[str, Any]
    kept: dict[str, Any]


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
# How long after its send a value stays shown that reads show only as the cloud's own
# copy (pending.Echo): a report from before the command can follow, seen up to 11.5 s
# after the send (2026-12-21).
ECHO_FOR = 30.0
# The cloud's clock is known to about half a second.
ECHO_SLACK = 1.0
# How long a setpoint a unit had in heat_cool can come back for a moment after a later
# command: seen 4 and 10 minutes after it (2026-12-22, 2026-12-20).
RECENT_FOR = 15 * 60
# Sends to one unit are at least this far apart: rapid commands may be dropped or
# applied out of order by the cloud.
MIN_SEND_GAP = 5.0
# The cloud refuses (400) setpoints and a fan speed for a unit whose record says off, and
# after a turn-on the unit's next report can still say that. Such a request is tried
# again until this long after the turn-on.
TURNING_ON = 15.0
# A request that can turn a unit on and waited longer than this (the rate limit, a new
# token, the request before it) reads the unit first: an off elsewhere may not have been
# seen yet.
LOOK_AFTER = 2.0
# A mode asked for here gives way to such an off only after a longer wait than for the
# request before it: in the seconds after an off from here, that one can look the same.
LONG_WAIT = MIN_SEND_GAP + 1.0
# How long a shutdown waits for the cancelled command tasks to end (they end at once).
SHUTDOWN_WAIT = 10.0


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


def _is_number(value: Any) -> bool:
    """A real number, not a bool and not None."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _copy_of(command: PendingCommand, record: dict[str, Any]) -> bool:
    """Whether a record's mode can be the cloud's copy of a command's request: the mode
    that POST carried (`posted_mode`, not the command's own, which a later command in
    the request can have replaced) is the one the record names. By that alone: the copy
    of a mode sent to a unit that is off can still say power 0, and so can someone's
    turn-on on its way, so power 0 proves no off of ours (the copy of an off names off)."""
    mode, seen = command.posted_mode, record.get("operationMode")
    return mode is not None and (seen == mode or (mode == "auto" and seen in AUTO_MODES))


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
        # loop.time() when the cloud last took a mode other than off.
        self._turned_on: dict[str, float] = {}
        # The request out to each unit, in its own task (_deliver): a request
        # runs to its end whatever happens to the call that started it.
        self._deliveries: dict[str, asyncio.Task[None]] = {}
        self._windows: dict[str, CALLBACK_TYPE] = {}
        self._shut_down = False

        # When each held device value was current; an older read or push never
        # replaces a newer value (FieldStamp).
        self._field_stamps: dict[str, dict[str, FieldStamp]] = {}
        # What reads alone showed, placeholders filled from earlier reads only:
        # a pushed value never confirms a command through a placeholder.
        self._last_read: dict[str, dict[str, Any]] = {}
        # loop.time() when the last read of each unit that got an answer started.
        self._read_at: dict[str, float] = {}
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
        # Per unit: the settle check after a heat_cool setpoint command
        # (settle.py), its timer and its running read, and the setpoints of
        # the unit's last report in auto.
        self._checks: dict[str, UnitCheck] = {}
        # Setpoints each unit reported in heat_cool, per key and value: until when.
        self._recent: dict[str, dict[str, dict[float, float]]] = {}
        # Values sent that the unit has not reported yet, per key: shown only.
        self._echoes: dict[str, dict[str, Echo]] = {}
        self._echo_timers: dict[str, CALLBACK_TYPE] = {}
        self._check_timers: dict[str, CALLBACK_TYPE] = {}
        self._check_tasks: dict[str, asyncio.Task[None]] = {}
        # Per unit: ends the check DEADLINE after the last caller's setpoints,
        # whatever else happened (a path that left it with no timer).
        self._check_watchdogs: dict[str, CALLBACK_TYPE] = {}
        self._last_auto: dict[str, dict[str, Any]] = {}
        # Per unit: setpoints a request into heat_cool carried without setting
        # them, with those sent in the mode before, and when it was accepted.
        self._carried: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # Per unit: the setpoints last sent while it was in another mode. The
        # adapter can apply them after the return to heat_cool, whatever their
        # age (docs/cloud-behavior.md).
        self._other_mode: dict[str, dict[str, Any]] = {}
        # Per unit: the last heat_cool setpoints the cloud took (hold.py), and
        # the task that sends the commands waiting behind them. Tests replace
        # the clocks.
        self._holds: dict[str, Hold] = {}
        self._hold_tasks: dict[str, asyncio.Task[None]] = {}
        self._hold_clock: Callable[[], float] = hass.loop.time
        self._wall_clock: Callable[[], float] = time.time
        # The read after each unit's last request, in its own task: the next
        # command does not wait for it. Its caller waits for it; every one still
        # running is in `_read_back_tasks`, which a shutdown ends.
        self._read_backs: dict[str, asyncio.Task[None]] = {}
        self._read_back_tasks: set[asyncio.Task[None]] = set()
        # One token per unit while it is on the account: a unit back under the same
        # serial gets a new one, so a read started for the old one is not kept.
        self._joined: dict[str, object] = {}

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
        if (check := self._checks.get(device_serial)) is not None:
            # A stale report during a check must not become what a reconnect
            # puts back.
            # A plain mode the unit has reported can not come undone any more.
            following = not (check.copy_only and check.confirmed)
            locked |= set(check.target) if following else set()
            if following and check.wanted is not None:
                locked.add(_GUARDED_KEYS["operationMode"])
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

    # ---- after a heat_cool setpoint command (settle.py) ----------------------

    def _superseded_repairs(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> list[PendingCommand]:
        """Repairs in a batch about to go out that must not: a caller's command comes
        first, and so does a reconnect being watched. A fan or vane command too: in one
        request with it, a repair could not be stopped any more."""
        repairs = [c for c in batch if c.repair is not None]
        if not repairs:
            return []
        check = self._checks.get(device_serial)
        guard = self._guards.get(device_serial)
        if (
            len(repairs) < len(batch)
            or self._shut_down
            or (guard is not None and guard.watch is not None)
        ):
            return repairs
        record = self.devices.get(device_serial, {})
        at = _parse_updated_at(record.get("updatedAt"))
        return [
            c for c in repairs
            if check is None
            or c.repair != (check, check.generation)
            # Changed since the check's read, by someone or by the unit itself.
            or not check.repair_due(record, at, c.commands)
        ]

    def _repair_not_due(
        self, device_serial: str, batch: list[PendingCommand], read: _Read | None
    ) -> _RepairSuperseded | None:
        """Why repairs about to go out must not, judged on the unit's newest record (the
        `read` made just before, if any), or None: no longer called for, or the range
        they would leave on the unit is not one it takes."""
        check = self._checks.get(device_serial)
        if check is None:
            return None  # _repairs_wanted refuses them.
        record = self.devices.get(device_serial, {})
        at = _parse_updated_at(record.get("updatedAt"))
        for command in batch:
            if command.repair != (check, check.generation):
                continue
            if not check.repair_due(record, at, command.commands):
                # Judged on that read at once (no second read: a stale report after it
                # could hide what it showed); without one, a little later.
                return _RepairSuperseded(
                    f"Repair for {device_serial} no longer called for",
                    _JUDGE_NOW if read is not None else None,
                    read,
                )
            if command.commands.get("operationMode", "auto") != "auto":
                continue
            problem = settle.invalid_range(
                {**settle.setpoints(record), **settle.setpoints(command.commands)},
                self._profile(device_serial),
            )
            if problem is not None:
                return _RepairSuperseded(
                    f"with the unit's other setpoint it would leave an invalid range "
                    f"({problem})",
                    _INVALID,
                )
        return None

    def _repairs_wanted(self, device_serial: str, batch: list[PendingCommand]) -> bool:
        """Whether repairs whose request is about to go out still should."""
        return not self._superseded_repairs(device_serial, batch) and not any(
            c.state == QUEUED and c.repair is None and c.commands.keys() & _GUARDED_KEYS
            for c in self.pending.get(device_serial, [])
        )

    @callback
    def _settle_sent(
        self,
        device_serial: str,
        batch: list[PendingCommand],
        held_before: dict[str, Any],
        request: dict[str, Any],
    ) -> None:
        """The cloud accepted a request: start, extend or re-arm the unit's check."""
        if device_serial not in self.devices:
            return  # It left the account while the request was out.
        now = self.hass.loop.time()
        stamp = _parse_updated_at(held_before.get("updatedAt"))
        explicit: dict[str, Any] = {}
        # Every setpoint the callers' commands carried, kept ones too.
        carried_by_callers: dict[str, Any] = {}
        mode_set: Any = None
        for command in batch:
            if command.repair is not None:
                continue
            carried_by_callers.update(settle.setpoints(command.commands))
            explicit.update(explicit_setpoints(command.commands, command.preserve))
            if "operationMode" in command.commands and "operationMode" not in command.preserve:
                mode_set = command.commands["operationMode"]
        check = self._checks.get(device_serial)
        was = settle.commanded_mode(held_before)
        if check is not None and check.known_off:
            was = "off"  # The record can be a copy of the last command, or from before it.
        in_auto = settle.commanded_mode(self.accepted_state(device_serial)) == "auto"
        if not in_auto and (values := settle.setpoints(request)):
            self._other_mode[device_serial] = {
                **self._other_mode.get(device_serial, {}), **values
            }
        if mode_set is not None and mode_set != "auto":
            self._carried.pop(device_serial, None)
            self._end_check(device_serial, f"mode set to {mode_set}")
            self._check_mode(device_serial, mode_set, request, stamp, check)
            if device_serial not in self._checks:
                self._check_copy(device_serial, mode_set, request, held_before)
            self._checks[device_serial].mode_sent(
                dt_util.utcnow(), self._echo_stamp(stamp), was
            )
            return
        if check is not None and check.copy_only and (in_auto or mode_set == "auto"):
            self._end_check(device_serial, "in heat_cool")
            check = None
        if check is not None and check.mode is not None:
            self._mode_check_sent(
                device_serial, check, batch, mode_set, explicit, request, held_before
            )
            if mode_set == "auto" and (
                values := self._other_mode.pop(device_serial, None)
            ):
                check.add_stale(values)
            return
        # Back in heat_cool: from here on they count for one check's time.
        other_mode = self._other_mode.pop(device_serial, None) if in_auto else None
        if explicit:
            if not in_auto:
                # Only heat_cool keeps two setpoints of its own (cloud-behavior.md).
                self._end_check(device_serial, None)
                return
            first = check is None
            if check is None:
                check = self._checks[device_serial] = UnitCheck(started=now)
            # A caller's new setpoints get the whole time again.
            check.started = now
            self._arm_watchdog(device_serial, check)
            was_auto = settle.commanded_mode(held_before) == "auto"
            check.sent(
                explicit,
                settle.setpoints(held_before),
                stamp,
                None if was_auto else self._last_auto.get(device_serial),
            )
            carried = self._carried.pop(device_serial, None)
            if first and carried and now - carried[0] <= settle.CHECK_DELAY:
                # A mode command just before carried these: a stale report can
                # bring them back too (live test T5).
                for values in carried[1]:
                    check.add_stale(values)
            if other_mode:
                check.add_stale(other_mode)
            check.replaced(carried_by_callers, held_before)
            if mode_set == "auto":
                check.mode_sent(dt_util.utcnow(), self._echo_stamp(stamp), was)
                if was != "auto":
                    check.back, check.back_at = True, now
                    check.from_off = was == "off"
        elif mode_set == "auto" and was not in ("auto", None):
            # Heat_cool alone, to a unit in another mode or off. It can stay in cool
            # (Austin 2026-12-22): the mode and the setpoints sent along are checked.
            if check is None:
                check = self._checks[device_serial] = UnitCheck(started=now)
            check.started = check.back_at = now
            check.back = True
            check.from_off = was == "off"
            check.mode_sent(dt_util.utcnow(), self._echo_stamp(stamp), was)
            self._arm_watchdog(device_serial, check)
            check.sent(
                settle.setpoints(request),
                settle.setpoints(held_before),
                stamp,
                self._last_auto.get(device_serial),
            )
            check.replaced(carried_by_callers, held_before)
            if other_mode:
                check.add_stale(other_mode)
        elif check is not None:
            for command in batch:
                if command.repair == (check, check.generation):
                    check.resends += 1  # counted when it went out, not when decided
                    if "operationMode" in command.commands:
                        check.back = False  # Once: from here on it is someone's.
            check.replaced(carried_by_callers, held_before)
            if mode_set == "auto":
                check.mode_sent(dt_util.utcnow(), self._echo_stamp(stamp), was)
            check.resent(stamp)
        else:
            carried_now = [v for v in (settle.setpoints(request), other_mode) if v]
            if any(c.repair is None for c in batch) and carried_now:
                since, earlier = self._carried.get(device_serial, (-math.inf, []))
                if now - since <= settle.CHECK_DELAY:
                    # Newest first, and few: one mode command after another.
                    carried_now += [v for v in earlier if v not in carried_now]
                self._carried[device_serial] = (now, carried_now[: settle.MAX_STALE])
            return
        self._arm_check(device_serial, settle.CHECK_DELAY, sent=True)

    @callback
    def _check_mode(
        self,
        device_serial: str,
        mode: str,
        request: dict[str, Any],
        stamp: datetime | None,
        before: UnitCheck | None,
    ) -> None:
        """Check a mode command, off included, sent close behind a heat_cool one.

        The unit may still apply that one a second time, and is then running in
        heat_cool, or in its last stage, on that command's setpoints.
        """
        hold = self._holds.get(device_serial)
        if before is not None and before.mode is not None:
            # A second mode command: what may come late is still the same.
            late_until, target, unsure = before.late_until, before.target, before.unsure
            stale = [{k: v} for k, values in before.stale.items() for v in values]
        elif hold is not None:
            late_until, target = hold.sent + settle.LATE_WINDOW, hold.target
            unsure = set(hold.target) if hold.uncertain else set()
            stale = [{k: v} for k, values in hold.stale.items() for v, _ in values]
        else:
            return
        if late_until <= self._hold_clock():
            return
        check = UnitCheck(
            started=self.hass.loop.time(),
            target={
                **target, **{k: float(v) for k, v in settle.setpoints(request).items()}
            },
            report_stamp=stamp,
            mode=mode,
            late_until=late_until,
            unsure=unsure - settle.setpoints(request).keys(),
        )
        for values in (target, *stale):
            check.add_stale(values)
        self._checks[device_serial] = check
        self._arm_watchdog(device_serial, check)
        self._arm_mode_check(device_serial, check)

    def _check_copy(
        self,
        device_serial: str,
        mode: str,
        request: dict[str, Any],
        held_before: dict[str, Any],
    ) -> None:
        """Check whether the cloud drops a mode command that nothing else can undo."""
        check = self._checks[device_serial] = UnitCheck(
            started=self.hass.loop.time(), mode=mode, copy_only=True
        )
        check.sent(
            settle.setpoints(request),
            settle.setpoints(held_before),
            _parse_updated_at(held_before.get("updatedAt")),
        )
        self._arm_watchdog(device_serial, check)
        self._arm_mode_check(device_serial, check)

    def _arm_mode_check(self, device_serial: str, check: UnitCheck) -> None:
        if check.copy_only:
            self._arm_check(device_serial, settle.COPY_DELAY, sent=True)
            return
        left = check.late_until - self._hold_clock()
        self._arm_check(
            device_serial, max(left + settle.MODE_MARGIN, settle.MODE_DELAY_MIN), sent=True
        )

    @callback
    def _mode_check_sent(
        self,
        device_serial: str,
        check: UnitCheck,
        batch: list[PendingCommand],
        mode_set: Any,
        explicit: dict[str, Any],
        request: dict[str, Any],
        held_before: dict[str, Any],
    ) -> None:
        """A request without a new other mode went out while a mode is checked."""
        now = self.hass.loop.time()
        stamp = _parse_updated_at(held_before.get("updatedAt"))
        if any(c.repair == (check, check.generation) for c in batch):
            # Sent again once, after the late command's time: a unit in another
            # mode from here on was put there by someone.
            self._end_check(device_serial, "the mode was sent again")
            return
        if mode_set == "auto":
            # Back in heat_cool: the setpoints are what counts from here, and the
            # older command may still bring its own back.
            was = settle.commanded_mode(held_before)
            check.from_off = "off" in (check.mode, was)
            check.mode, check.back, check.back_at = None, True, now
            check.mode_sent(
                dt_util.utcnow(), self._echo_stamp(stamp), "off" if check.known_off else was
            )
            check.started = now
            check.sent(settle.setpoints(request), settle.setpoints(held_before), stamp)
            check.replaced(request, held_before)
            self._arm_watchdog(device_serial, check)
            self._arm_check(device_serial, settle.CHECK_DELAY, sent=True)
            return
        if explicit:
            # The mode stands: only a call that names a mode replaces it. Setpoints
            # queued behind it can still go out, and in heat_cool those can come
            # late as well.
            check.sent(explicit, settle.setpoints(held_before), stamp)
            if settle.commanded_mode(self.accepted_state(device_serial)) == "auto":
                check.late_until = self._hold_clock() + settle.LATE_WINDOW
        else:
            check.resent(stamp)
        self._arm_mode_check(device_serial, check)

    def meant_off(self, device_serial: str) -> bool:
        """Whether an off just sent is still being checked: a unit seen running
        meanwhile was turned on by a command from before it."""
        check = self._checks.get(device_serial)
        return check is not None and check.mode == "off" and not check.copy_only

    @callback
    def _arm_check(self, device_serial: str, delay: float, sent: bool = False) -> None:
        """`sent`: a request was just accepted, which nothing has judged yet."""
        if cancel := self._check_timers.pop(device_serial, None):
            cancel()
        check = self._checks.get(device_serial)
        if check is None or self._shut_down:
            return
        if self.hass.loop.time() + delay > check.started + settle.DEADLINE:
            if sent:
                self._end_check(device_serial, "out of time")
            else:
                self._give_up(device_serial, "out of time")
            return
        check.arm += 1
        arm = check.arm

        @callback
        def _due(_now: Any) -> None:
            if self._checks.get(device_serial) is not check or check.arm != arm:
                return  # A newer arm owns the timer entry.
            self._check_timers.pop(device_serial, None)
            if self._shut_down:
                return
            task = self._start_task(
                self._settle(device_serial, check, arm),
                f"kumo_cloud settle {device_serial}",
            )
            self._check_tasks[device_serial] = task
            task.add_done_callback(
                lambda done: self._check_tasks.pop(device_serial, None)
                if self._check_tasks.get(device_serial) is done
                else None
            )

        self._check_timers[device_serial] = async_call_later(self.hass, delay, _due)

    @callback
    def _arm_watchdog(self, device_serial: str, check: UnitCheck) -> None:
        if cancel := self._check_watchdogs.pop(device_serial, None):
            cancel()
        if self._shut_down:
            return

        @callback
        def _expired(_now: Any) -> None:
            if self._checks.get(device_serial) is check:
                self._check_watchdogs.pop(device_serial, None)
                self._give_up(device_serial, "out of time")

        self._check_watchdogs[device_serial] = async_call_later(
            self.hass, settle.DEADLINE + settle.RETRY_DELAY, _expired
        )

    @callback
    def _give_up(self, device_serial: str, why: str | None) -> None:
        """End the check without the unit doing what it was told: from now on the
        entities show what it reports, and are told so."""
        check = self._checks.get(device_serial)
        if check is None:
            return
        self._end_check(device_serial, why)
        # A resend the unit never reported would stay shown to the end of its window.
        self._forget_shown(device_serial)
        if not self._shut_down:
            self.async_update_listeners()

    def _mode_refused(self, device_serial: str, check: UnitCheck) -> None:
        """Another mode was asked for after the one a check follows, and refused.

        Sending the one before it again would be nobody's wish. Setpoints are still
        checked, and what the unit has not reported yet stays shown.
        """
        record = self.devices.get(device_serial, {})
        at = _parse_updated_at(record.get("updatedAt"))
        undone = check.dropped(record, at) or (
            check.undone(record)
            # Else it is only the record from before the command.
            and None not in (at, check.report_stamp)
            and at > check.report_stamp
        )
        if check.mode is None:
            check.back = False
        else:
            self._end_check(device_serial, "a newer mode was refused")
        if undone:
            self._forget_shown(device_serial)
        self.async_update_listeners()

    @callback
    def _end_check(self, device_serial: str, why: str | None) -> None:
        if cancel := self._check_timers.pop(device_serial, None):
            cancel()
        if cancel := self._check_watchdogs.pop(device_serial, None):
            cancel()
        check = self._checks.pop(device_serial, None)
        if check is not None and (hold := self._holds.get(device_serial)) is not None:
            hold.judged = True
        if check is not None and why:
            _LOGGER.debug(
                "%s (%s): settle check ended: %s",
                self._unit_name(device_serial), device_serial, why,
            )

    def _check_busy(self, device_serial: str) -> bool:
        """A command waiting or out, or a reconnect being watched: not now."""
        guard = self._guards.get(device_serial)
        return (guard is not None and guard.watch is not None) or any(
            command.state in (QUEUED, IN_FLIGHT)
            for command in self.pending.get(device_serial, [])
        )

    async def _settle(self, device_serial: str, check: UnitCheck, arm: int) -> None:
        """Read the unit once its reports should have settled, and judge it."""

        def current() -> bool:
            # Any send re-arms the check: a read started before it is not the
            # unit's answer to it.
            return (
                not self._shut_down
                and self._checks.get(device_serial) is check
                and check.arm == arm
            )

        if not current():
            return
        if self._check_busy(device_serial):
            self._arm_check(device_serial, settle.BUSY_DELAY)
            return
        try:
            started = dt_util.utcnow()
            read_from = self.hass.loop.time()
            # One try: the check has its own retries, and a read left waiting out
            # a backoff would outlive it.
            raw = await self.api.get_device_details(device_serial, once=True)
        except Exception as err:  # noqa: BLE001  (the next try, or the end, follows)
            if not current():
                return
            _LOGGER.debug("Settle read of %s failed: %s", device_serial, err)
            self._retry_check(device_serial, check)
            return
        if not current():
            return
        if not self._zone_has(device_serial):
            self._end_check(device_serial, None)
            return
        if self._out_of_time(device_serial, check):
            return
        if not isinstance(raw, dict) or not raw:
            self._retry_check(device_serial, check)
            return
        try:
            kept = self._take_read(device_serial, raw, started, read_from)
            self._publish()
        except Exception:  # the next try, or the end, follows
            _LOGGER.exception("Settle read of %s could not be used", device_serial)
            if current():
                self._retry_check(device_serial, check)
            return
        if not current():
            return
        self._judge(device_serial, check, raw, kept)

    @callback
    def _judge(
        self,
        device_serial: str,
        check: UnitCheck,
        raw: dict[str, Any],
        kept: dict[str, Any],
    ) -> None:
        """Judge the unit on one read (`raw`, and the record kept from it): the check's
        own, or the one a repair made right before it would have gone out.

        The read is judged even with a command waiting or out: what it shows set
        elsewhere is retired, and a check it ends, ends. Only what it leaves to do, a
        repair or another read, waits for the commands (BUSY_DELAY): setting the read
        aside for a later one could judge a stale report instead. Not while a reconnect
        is watched (the read itself may have started that): its values are the guard's.
        """
        if self._out_of_time(device_serial, check):
            return
        if (guard := self._guards.get(device_serial)) is not None and guard.watch is not None:
            self._arm_check(device_serial, settle.BUSY_DELAY)
            return
        busy = self._check_busy(device_serial)
        raw_at = _parse_updated_at(raw.get("updatedAt"))
        if any(
            kept.get(key) != raw.get(key)
            for key in (
                *check.target, "operationMode", "power",
                *(("updatedAt",) if check.dropped(raw, raw_at) else ()),
            )
        ):
            # Something newer won a judged field: this read is not the unit's last word.
            if busy:
                self._arm_check(device_serial, settle.BUSY_DELAY)
            else:
                self._retry_check(device_serial, check)
            return
        verdict = check.judge(raw, raw_at)
        if verdict.result != settle.WAIT:
            # From here on only what the check knows is shown over the report: a value
            # set elsewhere must not stay hidden behind a command never reported.
            self._forget_shown(device_serial)
        name = self._unit_name(device_serial)
        for key, value in verdict.foreign.items():
            _LOGGER.debug(
                "%s (%s): %s changed elsewhere to %s; not sending it again",
                name, device_serial, key, value,
            )
        if verdict.result == settle.LOST and check.resends >= settle.MAX_RESENDS:
            # Nothing left to send or read: it ends now, commands waiting or not.
            _LOGGER.warning(
                "%s (%s) still shows %s after %d resends of %s",
                name, device_serial, verdict.lost, check.resends,
                verdict.payload(check.target),
            )
            self._give_up(device_serial, None)
        elif busy and verdict.result in (settle.WAIT, settle.LOST):
            # Judged again once the unit's commands are through.
            self._arm_check(device_serial, settle.BUSY_DELAY)
        elif verdict.result == settle.WAIT:
            self._retry_check(device_serial, check, verdict.copy)
        elif verdict.result == settle.LOST:
            # The setpoints found lost or right. Not one set elsewhere, even at
            # the value just read: it may be changed again before this goes out.
            payload = verdict.payload(check.target)
            _LOGGER.warning(
                "%s (%s) dropped a command: it shows %s, sent %s. Sending it again",
                name, device_serial, verdict.lost, payload,
            )
            self._start_task(
                self._repair(device_serial, payload, (check, check.generation)),
                f"kumo_cloud repair {device_serial}",
            )
        else:
            self._end_check(device_serial, f"verdict {verdict.result}")
            self.async_update_listeners()

    def _out_of_time(self, device_serial: str, check: UnitCheck) -> bool:
        """Whether the check is past its deadline: then it gives up."""
        if self.hass.loop.time() <= check.started + settle.DEADLINE:
            return False
        self._give_up(device_serial, "out of time")
        return True

    def _retry_check(
        self, device_serial: str, check: UnitCheck, copy: bool = False
    ) -> None:
        check.retries += 1
        if check.retries > settle.MAX_RETRIES:
            self._give_up(device_serial, "no usable report")
            return
        # A command still in the cloud: not before the cloud has given up on it.
        left = check.started + settle.COPY_DELAY - self.hass.loop.time() if copy else 0
        self._arm_check(device_serial, max(settle.RETRY_DELAY, left))

    async def _repair(
        self,
        device_serial: str,
        payload: dict[str, Any],
        repair: tuple[UnitCheck, int],
    ) -> None:
        try:
            await self.async_send(device_serial, payload, repair=repair)
        except _RepairSuperseded as err:
            _LOGGER.debug("Repair for %s superseded: %s", device_serial, err)
            if (
                self._checks.get(device_serial) is repair[0]
                and repair[0].generation == repair[1]
                and device_serial not in self._check_timers
            ):
                # Not replaced by a newer command (a reconnect watch, or a
                # command that then failed): judge the unit again later. A
                # command that went out instead has armed the full wait.
                if err.then == _INVALID:
                    _LOGGER.warning(
                        "%s (%s): not sending %s again: %s",
                        self._unit_name(device_serial), device_serial, payload, err,
                    )
                    self._give_up(device_serial, None)
                elif err.then == _READ_FAILED:
                    self._retry_check(device_serial, repair[0])
                elif err.then == _JUDGE_NOW and err.read is not None:
                    # The read that stopped it is the one judged: a stale report
                    # after it must not bring the repair back.
                    self._judge(device_serial, repair[0], err.read.raw, err.read.kept)
                else:
                    self._arm_check(
                        device_serial, 0 if err.then == _JUDGE_NOW else settle.BUSY_DELAY
                    )
        except Exception as err:  # noqa: BLE001  (a background task: log it)
            if self._checks.get(device_serial) is repair[0] and (
                repair[0].generation == repair[1]
            ):
                _LOGGER.warning(
                    "Could not send %s (%s) its command again (%s): %s",
                    self._unit_name(device_serial), device_serial, payload, err,
                )
                self._give_up(device_serial, None)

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
        """What the entities show: what the unit was told, until that has failed.

        The unit's newest report with its pending commands applied, oldest first.
        Where a late report undid a command (an older setpoint back, a unit running
        again after an off), the command stays shown while the settle check can
        still put it right; the report shows once the check gives up. A change made
        elsewhere shows at once.
        """
        record = dict(self.devices.get(device_serial, {}))
        if not record:
            return record
        echoes = {
            key: echo.value for key, echo in self._echoes.get(device_serial, {}).items()
        }
        apply_values(record, echoes)
        busy = self._pending_keys(device_serial) | echoes.keys()
        for command in self.pending.get(device_serial, []):
            if command.set_elsewhere:
                continue  # Its request may still be out, but it is not sent.
            command.show(record)
            busy |= command.kept.keys()
        if (check := self._checks.get(device_serial)) is not None:
            report = self.devices[device_serial]
            check.cover(record, report, busy, _parse_updated_at(report.get("updatedAt")))
            # The check knows better about the keys it follows, or has followed.
            busy |= check.target.keys() | check.elsewhere
        hold = self._holds.get(device_serial)
        if hold is not None and not hold.judged:
            # For setpoints without a check, as after a bare mode change to heat_cool.
            hold.overlay(record, busy, self._hold_clock(), older=True)
        return record

    def _pending_keys(self, device_serial: str, uncertain: bool = True) -> set[str]:
        """Keys a command on its way sets: newer than anything a check knows.
        `uncertain`: also ones whose request was cut off. Not held setpoints that were
        set elsewhere meanwhile: they do not go out."""
        return {
            key for command in self.pending.get(device_serial, [])
            for key in command.commands
            if (uncertain or not command.uncertain) and not command.set_elsewhere
        }

    @callback
    def _note_report(self, device_serial: str, report: dict[str, Any]) -> None:
        """Keep a report at once. It clears no command: only _take_read does."""
        self.devices[device_serial] = report
        # Before the report joins the unit's recent setpoints: it is judged against what
        # was known before it.
        self._drop_held_set_elsewhere(device_serial, report)
        self._read_kept_again(device_serial)
        if (check := self._checks.get(device_serial)) is not None:
            at = _parse_updated_at(report.get("updatedAt"))
            if check.watch_mode(report, at, self.hass.loop.time()):
                self._forget_shown(device_serial)
        if (auto := auto_setpoints(report)) is not None:
            self._last_auto[device_serial] = auto
            until = self.hass.loop.time() + RECENT_FOR
            for key, value in auto.items():
                self._recent.setdefault(device_serial, {}).setdefault(key, {})[
                    float(value)
                ] = until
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
        updated_at: datetime | None = None,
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

        A read that shows a command only as the cloud's copy of it (`updated_at` is
        the read's own) clears it too, but the entities keep showing it for a while
        (pending.Echo).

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
            keys = _own_keys(command, queue[1:], (shown, report))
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
            if command.uncertain and not ended:
                self._arrived(device_serial, command, keys)
            self._keep_echoes(device_serial, command, () if ended else keys, shown, updated_at)
        if cleared:
            # The timer may have been armed for the head that went.
            self._reschedule_window(device_serial)

    @callback
    def _arrived(
        self, device_serial: str, command: PendingCommand, keys: Collection[str]
    ) -> None:
        """The cloud's record shows a command whose request was cut off: it took it."""
        hold = self._holds.get(device_serial)
        sent = settle.setpoints(command.commands)
        if hold is not None and hold.uncertain and sent and sent.keys() <= set(keys) and all(
            hold.target.get(key) == value for key, value in sent.items()
        ):
            hold.uncertain = False

    def _echo_stamp(self, before: datetime | None) -> datetime | None:
        """Up to which updatedAt a record is the cloud's own: an off or a turn-on moves it
        at once, to the moment the cloud took it (2026-12-22)."""
        now = self._cloud_time()
        if now is None or before is None:
            return before
        return max(before, datetime.fromtimestamp(now + ECHO_SLACK, UTC))

    @callback
    def _keep_echoes(
        self,
        device_serial: str,
        command: PendingCommand,
        keys: Collection[str],
        read: dict[str, Any],
        updated_at: datetime | None,
    ) -> None:
        """Keep showing the values of a cleared command the unit has not reported."""
        echoes = self._echoes.setdefault(device_serial, {})
        for key in command.commands:
            echoes.pop(key, None)  # an older command's
            if key in keys and is_echo(key, read, updated_at, command.stamp):
                echoes[key] = Echo(
                    command.commands[key], command.accepted_at + ECHO_FOR, command.stamp
                )
        self._arm_echoes(device_serial)

    @callback
    def _arm_echoes(self, device_serial: str) -> None:
        """Drop the unit's echoes whose time is over, and wait for the next one's."""
        if cancel := self._echo_timers.pop(device_serial, None):
            cancel()
        now = self.hass.loop.time() + 0.05  # a timer can fire a little early
        left = {
            key: echo
            for key, echo in self._echoes.pop(device_serial, {}).items()
            if echo.until > now
        }
        if not left or self._shut_down:
            return
        self._echoes[device_serial] = left

        @callback
        def _over(_now: Any) -> None:
            self._echo_timers.pop(device_serial, None)
            over = self.hass.loop.time() + 0.05
            record = self.devices.get(device_serial, {})
            if any(
                echo.until <= over and not echo.shown_in(key, record)
                for key, echo in self._echoes.get(device_serial, {}).items()
            ):
                self._start_task(
                    self._end_echoes(device_serial), f"kumo_cloud read {device_serial}"
                )
            else:
                self._arm_echoes(device_serial)

        self._echo_timers[device_serial] = async_call_later(
            self.hass, min(e.until for e in left.values()) - now + 0.05, _over
        )

    async def _end_echoes(self, device_serial: str) -> None:
        """Read the unit before showing its report over a value sent: the last one may
        be from before the command, with the push of a newer one missed."""
        try:
            await self.async_refresh_device(device_serial)
        finally:
            self._arm_echoes(device_serial)
            if not self._shut_down:
                self.async_update_listeners()

    @callback
    def _forget_shown(
        self,
        device_serial: str,
        followed: Collection[str] = (*settle.SETPOINTS, "operationMode"),
    ) -> None:
        """The settle check has judged its keys: what is sent for them no longer shows
        over the report, where the unit never reported it."""
        followed = set(followed)
        for key in followed:
            self._echoes.get(device_serial, {}).pop(key, None)
        self._drop_pending(
            device_serial,
            [
                c for c in self.pending.get(device_serial, [])
                if c.state == SENT and c.commands.keys() <= followed
            ],
        )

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
            # Commands not sent yet belong to a running call, and commands out
            # to the cloud to their request's task: each removes its own if it
            # is never accepted. Ended ones have a read out.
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

    def accepted_state(
        self, device_serial: str, settled: bool = True
    ) -> dict[str, Any]:
        """The unit's newest report with only its trusted accepted commands applied.

        What a call decides from, and where a preserved key's value comes from
        when its request is built. Left out: commands not sent yet or still out
        (the cloud may refuse them), a command whose request was cut off
        (uncertain) and one whose window ended unreported. None of those may go
        out again as if the unit held it.
        """
        record = dict(self.devices.get(device_serial, {}))
        if not record:
            return record
        for command in self.pending.get(device_serial, []):
            if (
                command.state == SENT
                and not command.uncertain
                and command.window_over_at is None
            ):
                command.apply(record)
        # A command whose request was cut off is not in the record above, so it must
        # not keep an older setpoint there from being put right.
        busy = self._pending_keys(device_serial, uncertain=False)
        if settled and (check := self._checks.get(device_serial)) is not None:
            # The sent setpoints over a stale report (settle.py). Not for the
            # reconnect guard's own bookkeeping (settled=False).
            check.overlay(record, busy, older=True)
        if settled and (hold := self._holds.get(device_serial)) is not None:
            hold.overlay(record, busy, self._hold_clock(), older=True)
        return record

    def undecided_keys(self, device_serial: str) -> set[str]:
        """Keys of commands whose fate is not known yet: not sent, still out, or
        cut off before the cloud answered. Any of them may still not hold."""
        return {
            key
            for command in self.pending.get(device_serial, [])
            if (command.state != SENT or command.uncertain) and not command.set_elsewhere
            for key in command.commands
        }

    async def async_send(
        self,
        device_serial: str,
        commands: dict[str, Any],
        preserve: Collection[str] = (),
        repair: Any = None,
    ) -> None:
        """Send one call's commands to a unit, after the calls before it.

        The commands show at once. Requests to a unit go one at a time, at least
        MIN_SEND_GAP apart; commands queued behind a request go out together in
        the next one (last write wins per key). `preserve` names keys to keep at
        what the unit holds, such as the setpoints that go with a mode: their
        values are read from accepted_state when the request is built, never
        from a command the cloud has not accepted, which it may still refuse, and
        again right before each try of the POST (_deliver).

        In heat_cool, setpoints that differ from the ones sent just before wait
        until the unit confirms those, two minutes at most (hold.py). Their call
        returns at once, as a success; if the cloud then refuses them, or a report
        shows a setpoint changed elsewhere meanwhile, that is logged and the entity
        goes back to what the unit reports.

        Each caller gets its own result. A request, once out, runs to its end in
        its own task (_deliver), whatever happens to the call that started it:
        a caller that is cancelled only stops waiting, and its command, already
        on its way, is accepted or refused with the rest of the request. A
        cancelled caller never causes a request, and nothing is sent twice
        because of one.
        """
        entry = PendingCommand(
            dict(commands), frozenset(preserve) - commands.keys(), repair=repair,
            asked=self._cloud_time(), called=self.hass.loop.time(),
            was=settle.commanded_mode(self.accepted_state(device_serial)),
        )
        # What is sent now is what the unit is meant to be in: a reconnect puts
        # this back, not what the unit was in before it. A settle repair sends
        # what the guard was already told.
        if repair is None and (
            note := self._guards.setdefault(device_serial, ReconnectGuard()).commanded(
                commands
            )
        ):
            _LOGGER.debug("%s (%s): %s", self._unit_name(device_serial), device_serial, note)
        if repair is None and settle.setpoints(commands):
            # Seen before this call: never a change made elsewhere since (hold.py).
            now = self.hass.loop.time()
            for key, values in self._recent.get(device_serial, {}).items():
                entry.had[key] = [value for value, until in values.items() if until > now]
            for key, value in settle.setpoints(self.devices.get(device_serial, {})).items():
                entry.had.setdefault(key, []).append(value)
        if repair is None and settle.setpoints(commands) and "operationMode" not in commands:
            entry.meant_for = settle.commanded_mode(self.device_state(device_serial))
            if "operationMode" not in self.undecided_keys(device_serial):
                entry.told = settle.commanded_mode(self.accepted_state(device_serial))
        if entry.preserve and "operationMode" in entry.commands:
            # Shown until the request is built and their values are known: the check's
            # cover is for the mode before, and an older report's setpoints would show.
            before = self.device_state(device_serial)
            entry.kept = {k: before[k] for k in entry.preserve if _is_number(before.get(k))}
        try:
            self.pending.setdefault(device_serial, []).append(entry)
            self._reschedule_window(device_serial)
            self.async_update_listeners()
            async with self._send_locks.setdefault(device_serial, asyncio.Lock()):
                # A request whose caller was cancelled is still out: its command
                # may be this one, and the next request waits for it.
                await self._wait_for_delivery(device_serial)
                if entry.state == QUEUED and not entry.held:
                    await self._send_queued(device_serial, entry)
            # Outside the lock: a slow read must not keep the next command.
            if entry.state == SENT and (task := self._read_backs.get(device_serial)):
                await asyncio.wait({task})
        except BaseException:
            # Only a command not sent yet goes with its caller. One already out
            # is the request's to accept or refuse.
            if entry.state == QUEUED:
                self._drop_pending(device_serial, [entry])
                self._unlearn(device_serial, [entry])
            # A cancelled refresh does not tell the entities; tell them here.
            self.async_update_listeners()
            raise
        if entry.error is not None:
            raise entry.error
        if entry.uncertain:
            raise KumoCloudError(
                f"The request to {device_serial} was cut off before the cloud "
                "answered; it may or may not have reached the unit"
            )
        if entry.held and entry.state in (QUEUED, IN_FLIGHT):
            return  # The hold's task sends it.
        if entry.state != SENT:
            raise KumoCloudError(f"The command to {device_serial} was not sent")

    async def _wait_for_delivery(self, device_serial: str) -> None:
        """Wait for the unit's request still out, if any.

        asyncio.wait raises nothing from the task and does not cancel it when
        this caller is cancelled; it raises CancelledError only for that.
        """
        task = self._deliveries.get(device_serial)
        if task is not None and not task.done():
            await asyncio.wait({task})

    async def _send_queued(self, device_serial: str, owner: PendingCommand) -> None:
        """Send every queued command of the unit as one request. Caller holds the lock."""
        if self._shut_down:
            raise KumoCloudError(f"Not sending to {device_serial}: shutting down")
        loop = self.hass.loop
        wait = self._last_send.get(device_serial, -math.inf) + MIN_SEND_GAP - loop.time()
        if wait > 0:
            _LOGGER.debug("Rate limiting device %s: waiting %.1fs", device_serial, wait)
            await asyncio.sleep(wait)
        if self._shut_down:
            raise KumoCloudError(f"Not sending to {device_serial}: shutting down")
        batch = [c for c in self.pending.get(device_serial, []) if c.state == QUEUED]
        if owner not in batch:
            # A poll dropped the unit's queue during the wait (the unit left the
            # account, perhaps to come back): the command went with it. Sending
            # would send nothing, or another call's commands, and report success.
            raise KumoCloudError(
                f"Unit {device_serial} was dropped from the account while the command waited"
            )
        add_mode = await self._look_before_a_range(device_serial, batch)
        if self._shut_down:
            raise KumoCloudError(f"Not sending to {device_serial}: shutting down")
        # From here until the request's task holds the batch, nothing awaits: a
        # command marked in flight always has a task that decides it.
        looked_for, batch = batch, []
        queued = [c for c in self.pending.get(device_serial, []) if c.state == QUEUED]
        while queued:
            if (
                queued[0].meant_for == "auto"
                and queued[0] not in looked_for
                and not any("operationMode" in c.commands for c in queued)
            ):
                break  # Asked for during that read: it gets its own, and goes first.
            batch.append(queued.pop(0))
        if owner not in batch:
            return  # Refused, or dropped with its unit: its caller has the error.
        if superseded := self._superseded_repairs(device_serial, batch):
            self._refuse(
                device_serial,
                superseded,
                _RepairSuperseded(f"Repair for {device_serial} superseded"),
            )
            batch = [c for c in batch if c not in superseded]
            if not batch:
                return
        if self._refuse_outdated(device_serial):
            batch = [c for c in batch if c.state == QUEUED]
            if not batch:
                return
        ready = self._not_held(device_serial, batch)
        if len(ready) < len(batch):
            self._start_hold(device_serial)
            if not ready:
                return
            batch = ready
        elif any(c.held for c in batch):
            hold = self._holds.get(device_serial)
            _LOGGER.info(
                "%s (%s): held setpoints go out %.0f s after the ones before them (%s)",
                self._unit_name(device_serial), device_serial,
                self._hold_clock() - hold.sent if hold else 0,
                (hold and hold.decide(self._hold_clock())) or "no longer need to wait",
            )
        still_wanted: Callable[[], bool] | None = None
        if asked := self._without_mode(batch):
            last = asked[-1]
            if add_mode and self.fell_out(device_serial):
                # A range for a unit that fell out of heat_cool, or never got it.
                last.commands["operationMode"] = "auto"
                still_wanted = partial(self._range_wanted, device_serial)
            elif last.told not in (None, "off", last.meant_for) and (
                last.meant_for not in (None, "off")
                and self._still_told(device_serial, last.told)
            ):
                # The unit has not reported the mode shown yet. The setpoints are meant for
                # it. They do not undo an off that can have come from elsewhere.
                last.commands["operationMode"] = last.meant_for
                still_wanted = partial(self._still_told, device_serial, last.told)
            elif any(c.meant_for == "auto" for c in asked):
                still_wanted = partial(self._range_alone_wanted, device_serial)
        # What the unit held as the request went out (settle check).
        held_before = dict(self.devices.get(device_serial, {}))
        request = self._request_for(device_serial, batch)
        if not request:
            # Only keys to keep, and the unit holds none of them: nothing to send.
            now = loop.time()
            for command in batch:
                command.accept(now)
            self._drop_pending(device_serial, batch)
            self.async_update_listeners()
            return
        for command in batch:
            command.state = IN_FLIGHT
            command.kept = {}
            command.stamp = _parse_updated_at(held_before.get("updatedAt"))
        delivery = self._deliver(device_serial, batch, request, held_before, still_wanted)
        try:
            task = self._start_task(delivery, f"kumo_cloud command {device_serial}")
        except BaseException as err:
            delivery.close()
            self._refuse(device_serial, batch, err)
            raise
        self._deliveries[device_serial] = task

        def _done(finished: asyncio.Task[None]) -> None:
            if self._deliveries.get(device_serial) is finished:
                del self._deliveries[device_serial]
            if not finished.cancelled() and (err := finished.exception()) is not None:
                _LOGGER.error(
                    "Command task for %s failed", device_serial, exc_info=err
                )
            if any(c.state == IN_FLIGHT for c in batch):
                # _deliver ended without deciding them (an error escaped it):
                # whether the request went out is not known; treat it as cut off.
                self._cut_off(device_serial, batch)

        task.add_done_callback(_done)
        await asyncio.wait({task})

    def _request_for(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> dict[str, Any]:
        """One request for a batch: last write wins per key, and the keys to keep that no
        command sets take what the unit holds now (accepted_state).

        Built again at the request's last look before each POST, after its last read
        (_deliver), and for what is left of a batch: each build starts from what the
        calls asked for, never from values kept by an earlier build."""
        for command in batch:
            for key in command.preserve:
                command.commands.pop(key, None)
        request: dict[str, Any] = {}
        for command in batch:
            request.update(command.commands)
        keep = frozenset().union(*(c.preserve for c in batch)) - request.keys()
        if keep:
            held = self.accepted_state(device_serial)
            resolved = {key: held[key] for key in keep if _is_number(held.get(key))}
            for command in batch:
                # What is sent for them is shown, and cleared by a read, as the
                # command's own values.
                command.commands.update(
                    {key: value for key, value in resolved.items() if key in command.preserve}
                )
            request.update(resolved)
            # They go out as what the unit is meant to be in, like an explicit
            # value: a reconnect puts back what was sent.
            if resolved and (
                note := self._guards.setdefault(device_serial, ReconnectGuard()).commanded(
                    resolved
                )
            ):
                _LOGGER.debug(
                    "%s (%s): %s", self._unit_name(device_serial), device_serial, note
                )
        return request

    def _in_queue(self, device_serial: str, batch: list[PendingCommand]) -> bool:
        """Whether a request's commands are still the unit's. Only the unit leaving the
        account takes commands off its queue while their request is out: a unit that
        comes back under the same serial has a new queue, without them."""
        queue = self.pending.get(device_serial, [])
        return all(any(c is queued for queued in queue) for c in batch)

    def _member(self, device_serial: str, batch: list[PendingCommand]) -> bool:
        """Whether the unit is still the one these commands were queued for: one of them
        is still on its queue. A unit back under the same serial has a new queue."""
        queue = self.pending.get(device_serial, [])
        return any(c is queued for c in batch for queued in queue)

    def _profile(self, device_serial: str) -> dict[str, Any] | None:
        profiles = self.device_profiles.get(device_serial) or [{}]
        profile = profiles[0] if isinstance(profiles, list) else profiles
        return profile if isinstance(profile, dict) else None

    def _range_problem(self, device_serial: str, request: dict[str, Any]) -> str | None:
        """Why a request would leave the unit a heat_cool range it does not take, or None.

        For a request in heat_cool that sets a setpoint, with values kept for its calls
        (_deliver): the other one is the unit's as it is known now (accepted_state), so
        a kept value read at the last look counts. What a call set itself was checked
        when it was made (climate.py). Not judged while either setpoint is unknown: the
        cloud then decides."""
        if not settle.setpoints(request):
            return None
        state = self.accepted_state(device_serial)
        if request.get("operationMode", settle.commanded_mode(state)) != "auto":
            return None
        values = {**settle.setpoints(state), **settle.setpoints(request)}
        if not all(_is_number(values.get(key)) for key in settle.SETPOINTS):
            return None
        return settle.invalid_range(values, self._profile(device_serial))

    @callback
    def _abandon(
        self, device_serial: str, batch: list[PendingCommand], err: BaseException
    ) -> None:
        """Refuse the commands of a request that did not go out because its unit left
        (or the integration is stopping), with `err` for their callers. Nothing else of
        the unit's is touched: the serial may already belong to the unit come back."""
        for command in batch:
            if command.state != IN_FLIGHT:
                continue
            command.error, command.state = err, REFUSED
            if command.held:
                _LOGGER.warning(
                    "%s (%s): %s, held behind an earlier command, was not sent: %s",
                    self._unit_name(device_serial), device_serial, command.commands, err,
                )
        if self._in_queue(device_serial, batch):
            self._drop_pending(device_serial, batch)  # Shutting down: still queued.

    @callback
    def _stopped(self, device_serial: str, batch: list[PendingCommand]) -> None:
        """A delivery was cancelled (the integration stops), anywhere in it: the
        commands of `batch` not settled yet are cut off if their request went out
        (`posted`, set by the last look right before the POST), else refused. A
        request built again for some of them settles those itself."""
        live = [c for c in batch if c.state == IN_FLIGHT]
        if not live:
            return
        if any(c.posted for c in live):
            self._cut_off(device_serial, live)
            return
        # Nothing went out.
        why = "shutting down" if self._shut_down else "stopped before it went out"
        err = KumoCloudError(f"Not sending to {device_serial}: {why}")
        if self._in_queue(device_serial, live):
            self._refuse(device_serial, live, err)
        else:
            self._abandon(device_serial, live, err)

    def _start_task(
        self, coro: Coroutine[Any, Any, None], name: str
    ) -> asyncio.Task[None]:
        """A background task, cancelled with the entry when it unloads."""
        if self.config_entry is not None:
            return self.config_entry.async_create_background_task(self.hass, coro, name)
        return self.hass.async_create_background_task(coro, name)

    async def _deliver(
        self,
        device_serial: str,
        batch: list[PendingCommand],
        request: dict[str, Any],
        held_before: dict[str, Any] | None = None,
        still_wanted: Callable[[], bool] | None = None,
    ) -> None:
        """Send one request and decide every command it carries; then read back.

        Never leaves a command in flight: accepted, refused (dropped with the
        error for its caller) or, when this task is cancelled with the request
        out, accepted as uncertain: shown until a read shows it or its window
        ends, never taken as what the unit holds, never sent again.

        Right before each try of the POST (`gate`, asked by the API after any wait for
        the rate limit or a new token) the request must still be wanted, and still the
        unit's: a unit that left the account meanwhile, or came back under the same
        serial, gets nothing, and neither does any unit once the integration stops.
        Repairs and setpoints the hold released go by a read of the unit there (not with
        an off). The kept values are read again there, after that read, and a heat_cool
        request with kept values must leave a range the unit takes. Cancelled before any
        POST, its commands are refused: nothing went out.
        """
        loop = self.hass.loop
        if self._shut_down:
            # Shutdown began between the task's creation and its start.
            self._refuse(
                device_serial,
                batch,
                KumoCloudError(f"Not sending to {device_serial}: shutting down"),
            )
            return
        older = self._older_setpoints(device_serial, request, held_before or {})
        unwanted = KumoCloudError(_CHANGED_ELSEWHERE)
        explicit = [c for c in batch if "operationMode" in c.commands and c.meant_for is None]
        repairs = all(c.repair is not None for c in batch)
        if repairs:
            still_wanted = partial(self._repairs_wanted, device_serial, batch)
            unwanted = _RepairSuperseded(f"Repair for {device_serial} superseded")
            explicit = []
        # Released by the hold: setpoints that waited up to two minutes. They are read
        # for, unless the hold's own reads failed: then the cap decides (hold.py). Not
        # with an off: an off never waits for a read, and only a report already seen
        # keeps them out of it.
        late = any(c.held for c in batch)
        hold = self._holds.get(device_serial)
        read_late = (
            late
            and request.get("operationMode") != "off"
            and not (hold is not None and hold.read_failed)
        )
        stripped = False  # The held ones were set elsewhere meanwhile: they stay out.
        went_out = False  # A try passed the last look: the POST went to the cloud.

        async def wanted() -> bool:
            nonlocal unwanted, held_before, older, stripped
            newer_off = partial(self._off_waits, device_serial)
            if explicit and request["operationMode"] != "off" and newer_off():
                unwanted = KumoCloudError(_OFF_SINCE)
                return False
            mode_look = request.get("operationMode") not in (None, "off") and not (
                explicit and loop.time() - explicit[-1].called <= LONG_WAIT
            )
            # True: no read was needed; else the read made here (False: it failed).
            read: _Read | bool | None = True
            if mode_look or repairs or read_late:
                # A repair, and setpoints released by the hold, go by the unit's newest
                # record: read it if the last read is older than LOOK_AFTER.
                since = self._read_at.get(device_serial, -math.inf)
                if mode_look and not (repairs or read_late):
                    since = max(
                        since, [c for c in batch if "operationMode" in c.commands][-1].called
                    )
                if loop.time() - since > LOOK_AFTER:
                    read = await self._read_for_a_range(device_serial, batch)
                if self._shut_down or read is None:
                    unwanted = KumoCloudError(_GONE)
                    return False
                # The unit as that read found it is what the request changes.
                held_before = dict(self.devices.get(device_serial, {}))
                older = self._older_setpoints(device_serial, request, held_before)
                for command in batch:
                    command.stamp = _parse_updated_at(held_before.get("updatedAt"))
            if mode_look:
                if explicit:
                    if newer_off():
                        unwanted = KumoCloudError(_OFF_SINCE)
                        return False
                    if self._turned_off_since(device_serial, explicit[-1]):
                        unwanted = KumoCloudError(_TURNED_OFF)
                        self._end_check(device_serial, "turned off elsewhere")
                        self._forget_shown(device_serial)
                        return False
                elif not read and not repairs:
                    unwanted = KumoCloudError(_NOT_READ)
                    return False
            if late and any(c.held and c.set_elsewhere for c in batch):
                unwanted, stripped = KumoCloudError(_SET_ELSEWHERE), True
                return False
            if repairs:
                if not read:
                    unwanted = _RepairSuperseded(
                        f"Repair for {device_serial}: the unit could not be read", _READ_FAILED
                    )
                    return False
                fresh = read if isinstance(read, _Read) else None
                if (why := self._repair_not_due(device_serial, batch, fresh)) is not None:
                    unwanted = why
                    return False
            if still_wanted is not None and not still_wanted():
                return False
            # The values kept for the calls are the unit's as it is now, after the last
            # read: built again from what the calls asked for, and the whole request
            # must leave a range the unit takes.
            request.clear()
            request.update(self._request_for(device_serial, batch))
            older = self._older_setpoints(device_serial, request, held_before or {})
            if not request:
                unwanted = KumoCloudError(f"Nothing left to send to {device_serial}")
                return False
            # Only for a call that asked for a setpoint and keeps the other: a plain
            # switch to heat_cool goes with whatever pair the unit has, as it always did.
            if any(c.preserve and settle.setpoints(c.asked_for()) for c in batch) and (
                problem := self._range_problem(device_serial, request)
            ):
                unwanted = KumoCloudError(
                    f"Not sent: it would leave an invalid range ({problem})"
                )
                return False
            return True

        async def gate() -> bool:
            """The last look before each POST: the request must still be the unit's.
            Nothing awaits between this and the POST. A unit that left (or a shutdown)
            while the request waited to go out is seen before the look, as well as after
            its read: nothing of the look (the request built again, a check ended, a
            value no longer shown) touches a unit come back under the same serial."""
            nonlocal went_out

            def still_ours() -> None:
                if self._shut_down:
                    raise _Gone(f"Not sending to {device_serial}: shutting down")
                if not self._in_queue(device_serial, batch):
                    raise _Gone(_REMOVED)

            still_ours()
            ok = await wanted()
            still_ours()
            if ok:
                went_out = True
                for command in batch:
                    command.posted = True
                    command.posted_mode = request.get("operationMode")
            return ok

        # One handler for a cancel anywhere below, the read before heat_cool goes
        # along and the request built again included (_stopped).
        try:
            try:
                try:
                    response = await self._send_to_a_unit_turning_on(
                        device_serial, request, gate
                    )
                finally:
                    # The rate limit counts requests that went out, for the unit they were
                    # for: not a last look that refused, nor a unit that left meanwhile.
                    if went_out and self._in_queue(device_serial, batch):
                        self._last_send[device_serial] = loop.time()
            except _Gone as err:
                _LOGGER.debug("Not sending %s to %s: %s", request, device_serial, err)
                self._abandon(device_serial, batch, err)
                return
            except CommandSuperseded:
                if stripped:
                    # What else the request carried still goes, as asked for: a mode, a fan
                    # or vane change, built again without the held setpoints.
                    held = [c for c in batch if c.held]
                    rest = [c for c in batch if not c.held]
                    self._refuse(device_serial, held, unwanted)
                    self._forget_shown(device_serial, settle.SETPOINTS)
                    if rest:
                        await self._deliver(
                            device_serial, rest, self._request_for(device_serial, rest),
                            held_before,
                        )
                    return
                if (
                    "operationMode" not in request
                    and self.fell_out(device_serial)
                    and not any(c.repair is not None for c in batch)
                ):
                    # It fell out of heat_cool while the request waited for the rate limit
                    # or a new token: the range takes heat_cool along, after the same look.
                    read = await self._read_for_a_range(device_serial, batch)
                    if read is None and not self._in_queue(device_serial, batch):
                        # The unit left meanwhile, perhaps to come back: not its request.
                        self._abandon(device_serial, batch, KumoCloudError(_REMOVED))
                        return
                    if read is False:
                        unwanted = KumoCloudError(_NOT_READ)
                    elif self._zone_has(device_serial):
                        last = [c for c in batch if c.meant_for is not None][-1]
                        request["operationMode"] = last.commands["operationMode"] = "auto"
                        held_before = dict(self.devices[device_serial])
                        await self._deliver(
                            device_serial, batch, request, held_before,
                            partial(self._range_wanted, device_serial),
                        )
                        return
                # A fan or vane call with setpoints that are no longer wanted still is.
                others = [
                    c for c in batch
                    if c.repair is None and c.meant_for is None and c not in explicit
                    and self._zone_has(device_serial)
                ]
                self._refuse(device_serial, [c for c in batch if c not in others], unwanted)
                if others:
                    rest = {k: v for c in others for k, v in c.commands.items()}
                    await self._deliver(device_serial, others, rest, held_before)
                return
            except KumoCloudUncertainError as err:
                # The request may have reached the cloud: never sent again.
                _LOGGER.warning(
                    "Command to device %s may or may not have arrived: %s", device_serial, err
                )
                self._cut_off(device_serial, batch)
                return
            except Exception as err:
                _LOGGER.error("Failed to send command to device %s: %s", device_serial, err)
                if not self._in_queue(device_serial, batch):
                    self._abandon(device_serial, batch, err)  # The unit left meanwhile.
                    return
                self._refuse(device_serial, batch, err)
                check = self._checks.get(device_serial)
                if check and check.wanted and any(
                    c.repair is None and c.commands.get("operationMode", check.wanted) != check.wanted
                    for c in batch
                ):
                    self._mode_refused(device_serial, check)
                return
        except asyncio.CancelledError:
            self._stopped(device_serial, batch)
            raise
        try:
            _LOGGER.debug(
                "Sent command to device %s: %s, Response: %s",
                device_serial, request, response,
            )
            # The window runs from when the cloud accepted the commands, not
            # from when they were asked for: a command that waited behind the
            # rate limit or a slow send must still get the whole window.
            accepted = loop.time()
            if not self._in_queue(device_serial, batch):
                # The unit left the account while the request was out, perhaps to come
                # back: the cloud took it, and nothing more is done for it here.
                for command in batch:
                    command.accept(accepted)
                return
            if (mode := request.get("operationMode")) is not None:
                self._turned_on.pop(device_serial, None)
                if mode != "off":
                    self._turned_on[device_serial] = accepted
                for command in self.pending.get(device_serial, []):
                    if command.state == QUEUED:
                        command.was = mode
            for command in batch:
                command.accept(accepted)
                command.stamp = self._echo_stamp(command.stamp)
            self._reschedule_window(device_serial)
            try:
                self._settle_sent(device_serial, batch, held_before or {}, request)
            except Exception:  # the commands were accepted all the same
                _LOGGER.exception("Settle check for %s failed", device_serial)
                self._end_check(device_serial, None)
            try:
                self._note_sent_setpoints(device_serial, request, held_before or {})
            except Exception:  # the commands were accepted all the same
                _LOGGER.exception("Hold for %s failed", device_serial)
                self._holds.pop(device_serial, None)
            if older is not None and any(c.repair is None for c in batch):
                for watcher in (
                    self._checks.get(device_serial), self._holds.get(device_serial)
                ):
                    if watcher is not None:
                        watcher.older = older
            self.async_update_listeners()
        except Exception as err:
            # The whole batch, accepted or not: one left without a window would
            # be shown forever, and its caller told it succeeded.
            _LOGGER.exception("Error handling the answer for %s", device_serial)
            self._refuse(device_serial, batch, err)
            return
        # Its own task: it happens once even if every caller was cancelled, and
        # the unit's next command does not wait for it.
        task = self._start_task(
            self._read_back(device_serial, self._membership(device_serial)),
            f"kumo_cloud read {device_serial}",
        )
        self._read_backs[device_serial] = task
        self._read_back_tasks.add(task)
        task.add_done_callback(self._read_back_tasks.discard)

    def _membership(self, device_serial: str) -> object:
        """The unit's token while it is on the account (`_joined`)."""
        return self._joined.setdefault(device_serial, object())

    async def _read_back(self, device_serial: str, member: object) -> None:
        """Wait a moment for a command to be processed, then read the unit,
        unless a newer command is already waiting to go out. A held one is not:
        it goes out much later. Not for a unit that left the account meanwhile."""
        await asyncio.sleep(1)
        if (
            not self._shut_down
            and self._joined.get(device_serial) is member
            and not any(
                c.state == QUEUED and not c.held
                for c in self.pending.get(device_serial, [])
            )
        ):
            await self.async_refresh_device(device_serial)

    # ---- setpoints waiting for the ones before them (hold.py) ---------------

    @callback
    def _note_sent_setpoints(
        self,
        device_serial: str,
        request: dict[str, Any],
        held_before: dict[str, Any],
        uncertain: bool = False,
    ) -> None:
        """A request the cloud took, or may have (`uncertain`): what a different one
        waits for."""
        if device_serial not in self.devices:
            return  # It left the account while the request was out.
        state = self.accepted_state(device_serial)
        mode = request.get("operationMode") or settle.commanded_mode(state)
        if mode != "auto" and ("operationMode" in request or not self.fell_out(device_serial)):
            # Only heat_cool applies a command twice.
            self._holds.pop(device_serial, None)
            return
        now = self._hold_clock()
        before = self._holds.get(device_serial)
        sets_temperature = "operationMode" in request or bool(settle.setpoints(request))
        if not sets_temperature and (
            before is None or before.restarted or now - before.sent >= hold_rule.CAP_OFF
        ):
            return
        if sets_temperature:
            target = {**settle.setpoints(state), **settle.setpoints(request)}
        else:
            # A fan or vane command close behind the setpoints: whether the
            # adapter applies those again with it is not known. Wait for a
            # report after this one.
            target, uncertain = before.target, before.uncertain
        hold = Hold(
            target={key: float(value) for key, value in target.items()},
            sent=now,
            sent_cloud=self._cloud_time(),
            newest=_parse_updated_at(held_before.get("updatedAt")),
            restarted=not sets_temperature,
            uncertain=uncertain,
        )
        # What the unit showed just now first: it may come back for the whole time.
        hold.add_stale(held_before)
        hold.add_stale(self._last_auto.get(device_serial))
        if before is not None:
            hold.follow(before)
        self._holds[device_serial] = hold

    @callback
    def _older_setpoints(
        self, device_serial: str, request: dict[str, Any], held_before: dict[str, Any]
    ) -> dict[str, list[float]] | None:
        """Setpoints from longer ago that may come back after this request, None if it
        sets neither a mode nor a setpoint.

        Taken before it goes out: a value first reported later was set elsewhere. So
        was, perhaps, the one held for a key this request does not set.
        """
        if "operationMode" not in request and not settle.setpoints(request):
            return None
        now = self.hass.loop.time()
        older = {}
        for key, values in self._recent.get(device_serial, {}).items():
            for value in [v for v, until in values.items() if until <= now]:
                del values[value]
            keep = request.get(key, held_before.get(key))
            older[key] = [v for v in values if v != keep]
        return older

    @callback
    def _not_held(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> list[PendingCommand]:
        """The commands of a batch that may go out now; the rest are marked held.

        Held: setpoints for a unit staying in heat_cool, while the ones sent
        before them are not confirmed and are not the same. A mode change takes
        everything waiting with it, as one request. A fan or vane command goes
        ahead, unless a waiting command sets the same thing.
        """
        waiting = self._must_wait(device_serial, batch)
        if not waiting:
            return batch
        ready = []
        blocked: set[str] = set()
        for command in batch:
            command.held = command in waiting or not blocked.isdisjoint(command.commands)
            if command.held:
                blocked |= command.commands.keys()
            else:
                ready.append(command)
        # Behind the ones that go: a read clears commands from the front.
        self.pending[device_serial].sort(key=lambda c: c.held and c.state == QUEUED)
        return ready

    def _must_wait(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> list[PendingCommand]:
        """The commands of a batch whose setpoints must wait for the ones before them."""
        hold = self._holds.get(device_serial)
        if hold is None or hold.decide(self._hold_clock()) is not None:
            return []
        waiting = [
            c for c in batch if _HOLD_KEYS & (c.commands.keys() | c.preserve)
        ]
        merged: dict[str, Any] = {}
        for command in waiting:
            merged.update(command.commands)
        state = self.accepted_state(device_serial)
        if (
            not waiting
            or "power" in merged
            or merged.get("operationMode", "auto") != "auto"
            or (
                self._hold_mode(device_serial) != "auto"
                and not self.fell_out(device_serial)
            )
            or (
                hold.shows({**settle.setpoints(state), **settle.setpoints(merged)})
                # The cloud takes no setpoints before the unit is on.
                and not self._still_off(device_serial)
            )
        ):
            return []
        return waiting

    def _cloud_time(self) -> float | None:
        """Now by the cloud's clock (epoch seconds), None until it is known."""
        offset = self.api.clock_offset
        return None if offset is None else self._wall_clock() + offset

    def _hold_mode(self, device_serial: str) -> str | None:
        """The mode the unit is in, or was put in by a request that was cut off."""
        mode = settle.commanded_mode(self.accepted_state(device_serial))
        if mode == "off" and self._still_off(device_serial):
            mode = "auto"
        for command in self.pending.get(device_serial, []):
            if command.uncertain and "operationMode" in command.commands:
                mode = command.commands["operationMode"]
        hold, record = self._holds.get(device_serial), self.devices.get(device_serial, {})
        if (
            mode == "auto"
            and hold is not None
            and settle.commanded_mode(record) == "off"
            and record.get("operationMode") != "auto"  # That is the cloud's copy.
            and self._changed_since(device_serial, hold.sent_cloud)
            and not self._still_off(device_serial)
        ):
            # The command is only still shown as accepted: someone's off is newer.
            return "off"
        return mode

    def _changed_since(self, device_serial: str, since: float | None) -> bool:
        """Whether the unit's record is from after a moment by the cloud's clock."""
        at = _parse_updated_at(self.devices.get(device_serial, {}).get("updatedAt"))
        return None not in (at, since) and at.timestamp() > since + ECHO_SLACK

    def _still_off(self, device_serial: str) -> bool:
        """Whether the unit's off is from before heat_cool turned it on (`still_off`)."""
        check, record = self._checks.get(device_serial), self.devices.get(device_serial, {})
        return check is not None and check.still_off(
            record, _parse_updated_at(record.get("updatedAt")), self.hass.loop.time()
        )

    @staticmethod
    def _without_mode(batch: list[PendingCommand]) -> list[PendingCommand]:
        """The calls that set setpoints, if nothing in the batch names a mode."""
        if any("operationMode" in c.commands for c in batch):
            return []
        return [c for c in batch if c.meant_for is not None]

    async def _look_before_a_range(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> bool:
        """Whether setpoints about to go out need heat_cool with them.

        They were set while the entity showed heat_cool, and the unit is not in it. It is read once more first: an
        off or another mode chosen elsewhere may not have been seen yet. Then the
        setpoints are refused: they were meant for heat_cool, and that choice is newer.
        """
        ranges = [c for c in self._without_mode(batch) if c.meant_for == "auto"]
        fell = self.fell_out(device_serial)
        if not ranges or not (fell or self._mode_elsewhere(device_serial)):
            return False
        hold = self._holds.get(device_serial)
        if hold is not None and hold.decide(self._hold_clock()) is None and (
            # Late reports still come: another mode proves nothing.
            not fell
            # Not yet: looked at when they go.
            or self._must_wait(device_serial, batch)
        ):
            return False
        read = await self._read_for_a_range(device_serial, batch)
        if read is None:
            return False
        if read and self.fell_out(device_serial):
            return True
        if not read or not self._range_fits(device_serial):
            queued = [c for c in self.pending.get(device_serial, []) if c.state == QUEUED]
            # A mode that was asked for meanwhile takes them along instead.
            if ranges := [c for c in self._without_mode(queued) if c in ranges]:
                why = _CHANGED_ELSEWHERE if read else _NOT_READ
                self._refuse(device_serial, ranges, KumoCloudError(why))
        return False

    def _turned_off_since(self, device_serial: str, command: PendingCommand) -> bool:
        """Whether someone turned the unit off after a mode was asked for here."""
        check = self._checks.get(device_serial)
        return (
            settle.commanded_mode(self.devices.get(device_serial, {})) == "off"
            and command.was not in ("off", None)
            and self._changed_since(device_serial, command.asked)
            # The first reports after a turn-on from here can still say off.
            and not (check is not None and check.known_off)
        )

    def _off_waits(self, device_serial: str) -> bool:
        return any(
            c.state == QUEUED and c.commands.get("operationMode") == "off"
            for c in self.pending.get(device_serial, [])
        )

    async def _read_for_a_range(
        self, device_serial: str, batch: list[PendingCommand]
    ) -> _Read | Literal[False] | None:
        """Read the unit now, for the commands of `batch`: the read, False if that
        failed, None if the unit left meanwhile: then nothing the read brings is kept,
        also when a unit came back under the same serial (_member). It is not that
        unit's read."""
        started, read_from = dt_util.utcnow(), self.hass.loop.time()

        def gone() -> bool:
            return (
                self._shut_down
                or not self._zone_has(device_serial)
                or not self._member(device_serial, batch)
            )

        try:
            raw = await self._hold_get(device_serial)
            if gone():
                return None
            if settle.commanded_mode(raw) is None:
                raise KumoCloudError("no mode in the record")
            kept = self._take_read(device_serial, raw, started, read_from)
            self._publish()
        except Exception as err:  # noqa: BLE001  (the calls get their own error)
            _LOGGER.debug("Read of %s before a range failed: %s", device_serial, err)
            return None if gone() else False
        return _Read(raw, kept)

    def _mode_elsewhere(self, device_serial: str) -> bool:
        """Whether the unit is in a mode that someone chose over heat_cool."""
        check, record = self._checks.get(device_serial), self.devices.get(device_serial, {})
        if check is not None and check.wanted == "auto":
            return check.elsewhere_mode(record, _parse_updated_at(record.get("updatedAt")))
        return self._hold_mode(device_serial) not in ("auto", None)

    def _range_fits(self, device_serial: str) -> bool:
        """Whether the unit is in heat_cool, or left it by itself."""
        mode = settle.commanded_mode(self.devices.get(device_serial, {}))
        return mode == "auto" or self.fell_out(device_serial)

    def _range_wanted(self, device_serial: str) -> bool:
        """Whether a range that heat_cool was added to should still go out, asked right
        before it does."""
        return self._range_fits(device_serial) and not self._mode_waits(device_serial)

    def _range_alone_wanted(self, device_serial: str) -> bool:
        """The same for a range that goes alone, to a unit in heat_cool. If the unit fell
        out of it while the request waited, _deliver looks again."""
        return not self.fell_out(device_serial) and self._not_elsewhere(device_serial)

    def _not_elsewhere(self, device_serial: str) -> bool:
        """Whether nothing shows that someone chose another mode over heat_cool."""
        hold = self._holds.get(device_serial)
        return (
            # Late reports still come: another mode proves nothing.
            (hold is not None and hold.decide(self._hold_clock()) is None)
            or not self._mode_elsewhere(device_serial)
        )

    def _still_told(self, device_serial: str, told: str) -> bool:
        """Whether the unit's mode is as it was when setpoints were asked for, and no
        newer one waits."""
        return settle.commanded_mode(
            self.accepted_state(device_serial)
        ) == told and not self._mode_waits(device_serial)

    def _mode_waits(self, device_serial: str) -> bool:
        return any(
            c.state == QUEUED and "operationMode" in c.commands
            for c in self.pending.get(device_serial, [])
        )

    def fell_out(self, device_serial: str) -> bool:
        """Whether the unit left the heat_cool it was sent by itself: a late command
        undid it, or the cloud dropped it. The check sends it again."""
        check, record = self._checks.get(device_serial), self.devices.get(device_serial, {})
        return check is not None and check.wanted == "auto" and (
            check.undone(record)
            or check.dropped(record, _parse_updated_at(record.get("updatedAt")))
        )

    @callback
    def _refuse_outdated(self, device_serial: str) -> bool:
        """Drop what waits for a unit that left heat_cool; whether it did.

        The mode was set in the app, or at the unit: newer than what waits, and a
        range means something else in it. Not when a command about to go out sets the
        mode, such as a restore after a reconnect. One that waits itself must have been
        asked for since.
        """
        held = self._held(device_serial)
        if (
            not held
            or self._hold_mode(device_serial) in ("auto", None)
            or self.fell_out(device_serial)
            or any(
                c.state == QUEUED and "operationMode" in c.commands
                and (not c.held or not self._changed_since(device_serial, c.asked))
                for c in self.pending.get(device_serial, [])
            )
        ):
            return False
        self._refuse(
            device_serial, held, KumoCloudError("the unit is no longer in heat_cool")
        )
        return True

    def _held(self, device_serial: str) -> list[PendingCommand]:
        return [
            c for c in self.pending.get(device_serial, []) if c.held and c.state == QUEUED
        ]

    @callback
    def _drop_held_set_elsewhere(self, device_serial: str, report: dict[str, Any]) -> None:
        """Drop the held setpoints if a report shows a setpoint set elsewhere since.

        Every read and push comes through here, so a later report that brings an older
        value back does not bring them back: once seen, they are gone. One setpoint is
        enough: a range is one request. Held ones already out to the cloud are marked;
        the request's last look before the POST leaves them out.
        """
        held = [
            c for c in self.pending.get(device_serial, [])
            if c.held and c.state in (QUEUED, IN_FLIGHT) and not c.set_elsewhere
        ]
        if not held or not self._set_elsewhere(device_serial, report, held):
            return
        _LOGGER.debug(
            "%s (%s): setpoints %s changed elsewhere while %s waited",
            self._unit_name(device_serial), device_serial,
            settle.setpoints(report), [c.commands for c in held],
        )
        for command in held:
            command.set_elsewhere = True
        if queued := [c for c in held if c.state == QUEUED]:
            self._refuse(device_serial, queued, KumoCloudError(_SET_ELSEWHERE))
        # The entities show the report, not the setpoints sent just before.
        self._forget_shown(device_serial, settle.SETPOINTS)

    @callback
    def _read_kept_again(self, device_serial: str) -> None:
        """A request still to go out shows the values kept for it as the unit has them
        now: one changed in the app shows at once. Its last look reads them again
        anyway, before the POST; once that went out, they are what was sent."""
        batch = [
            c for c in self.pending.get(device_serial, [])
            if c.state == IN_FLIGHT and not c.set_elsewhere
        ]
        if any(c.preserve for c in batch) and not any(c.posted for c in batch):
            self._request_for(device_serial, batch)

    def _set_elsewhere(
        self, device_serial: str, report: dict[str, Any], held: list[PendingCommand]
    ) -> bool:
        """Whether a report shows a setpoint that nobody here sent or saw: the unit's own
        report in heat_cool, on a value that is neither one sent or held nor one a late
        report can bring back (hold.py, settle.py), nor one the unit had when the held
        calls were made. Not a setpoint still on its way (realValues): that report says
        nothing about it yet.

        Only the setpoints the held calls asked for count. One only kept at what the
        unit has (the other side of a one-sided change) follows the app: it is read
        again at the request's last look."""
        asked = {key for c in held for key in settle.setpoints(c.asked_for())}
        values = {
            key: value for key, value in (auto_setpoints(report) or {}).items()
            if key in asked
        }
        if not values:
            return False
        known: dict[str, list[Any]] = {}

        def add(key: str, more: Collection[Any]) -> None:
            known.setdefault(key, []).extend(more)

        hold = self._holds.get(device_serial)
        for watcher in (hold, hold and hold.accepted):
            if watcher is None:
                continue
            for key, value in watcher.target.items():
                add(key, [value])
            for key, stale in watcher.stale.items():
                add(key, [value for value, _ in stale])
            for key, older in watcher.older.items():
                add(key, older)
        if (check := self._checks.get(device_serial)) is not None:
            for source in (check.target, check.stale, check.older):
                for key, value in source.items():
                    add(key, value if isinstance(value, list) else [value])
        for command in self.pending.get(device_serial, []):
            for key, value in settle.setpoints(command.commands).items():
                add(key, [value])
        for command in held:
            for key, had in command.had.items():
                add(key, had)
        real = report.get("realValues")
        return any(
            not (isinstance(real, dict) and key in real)
            and not any(settle._same(value, seen) for seen in known.get(key, []))
            for key, value in values.items()
        )

    @callback
    def _start_hold(self, device_serial: str) -> None:
        """Start the task that sends the unit's held commands, unless it runs."""
        running = self._hold_tasks.get(device_serial)
        if running is not None and not running.done():
            return
        task = self._start_task(
            self._run_hold(device_serial), f"kumo_cloud hold {device_serial}"
        )
        self._hold_tasks[device_serial] = task

        def _done(finished: asyncio.Task[None]) -> None:
            if self._hold_tasks.get(device_serial) is not finished:
                return
            del self._hold_tasks[device_serial]
            err: BaseException | None = None
            if not finished.cancelled() and (err := finished.exception()) is not None:
                _LOGGER.error("Hold task for %s failed", device_serial, exc_info=err)
            # Nothing else would ever send or drop them.
            if left := self._held(device_serial):
                self._refuse(
                    device_serial, left, err or KumoCloudError("the hold was stopped")
                )

        task.add_done_callback(_done)

    async def _run_hold(self, device_serial: str) -> None:
        """Read the unit until its held commands may go out, and send them."""
        last_read = -math.inf
        while self._held(device_serial) and not self._shut_down:
            now = self._hold_clock()
            hold = self._holds.get(device_serial)
            if self._refuse_outdated(device_serial):
                return
            left_auto = self._hold_mode(device_serial) not in (
                "auto", None
            ) and not self.fell_out(device_serial)
            if hold is None or left_auto or hold.decide(now) is not None:
                # left_auto: a restore after a reconnect puts the mode back, and
                # takes what waits with it.
                async with self._send_locks.setdefault(device_serial, asyncio.Lock()):
                    await self._wait_for_delivery(device_serial)
                    # Chosen under the lock: a call may have sent them meanwhile,
                    # and _send_queued decides again on what was sent last.
                    if held := self._held(device_serial):
                        await self._send_queued(device_serial, held[0])
                continue
            due = max(hold.sent + hold_rule.READ_FROM, last_read + hold_rule.READ_EVERY)
            if hold.read_failed or due > now:
                wake = hold.deadline() if hold.read_failed else min(due, hold.deadline())
                # Never long: a newer command can change what is waited for.
                await asyncio.sleep(min(max(wake - now, 0.05), hold_rule.READ_EVERY))
                continue
            last_read = now
            await self._hold_read(device_serial, hold, hold.deadline() - now)

    async def _hold_read(self, device_serial: str, hold: Hold, left: float) -> None:
        """One read during a hold; never past the moment the hold ends."""
        started = dt_util.utcnow()
        read_from = self.hass.loop.time()
        # Left to end by itself when it is late, not cancelled: it may be out
        # refreshing the token, and a new token that is lost cannot be asked for
        # again.
        read = self._start_task(
            self._hold_get(device_serial), f"kumo_cloud hold read {device_serial}"
        )
        try:
            done, _ = await asyncio.wait({read}, timeout=max(left, 0.1))
            if not done:
                raise KumoCloudConnectionError("still out when the hold ended")
            raw = read.result()
        except asyncio.CancelledError:
            if read.cancelled():
                hold.read_failed = True
                return
            raise
        except Exception as err:  # noqa: BLE001  (the cap ends the hold)
            _LOGGER.debug("Hold read of %s failed: %s", device_serial, err)
            hold.read_failed = True
            return
        if self._shut_down or not self._zone_has(device_serial):
            return
        if not isinstance(raw, dict) or not raw:
            hold.read_failed = True
            return
        try:
            kept = self._take_read(device_serial, raw, started, read_from)
            self._publish()
        except Exception:  # what waits is not lost with it: the cap sends it
            _LOGGER.exception("Hold read of %s could not be used", device_serial)
            hold.read_failed = True
            return
        # Not when a newer push beat it: the next read shows what that one said.
        if self._holds.get(device_serial) is hold and all(
            kept.get(key) == raw.get(key)
            for key in (
                *settle.SETPOINTS, "operationMode", "power", "connected", "realValues",
                "updatedAt",
            )
        ):
            what = hold.feed(
                raw,
                _parse_updated_at(raw.get("updatedAt")),
                self._cloud_time(),
            )
            _LOGGER.debug("%s: read during a hold: %s", device_serial, what)

    async def _hold_get(self, device_serial: str) -> dict[str, Any]:
        return await self.api.get_device_details(
            device_serial, once=True, timeout=hold_rule.READ_TIMEOUT
        )

    @callback
    def _forget_unit_hold(self, device_serial: str) -> None:
        """The unit left the account: its held commands will not go out."""
        self._holds.pop(device_serial, None)
        if held := self._held(device_serial):
            self._refuse(
                device_serial, held, KumoCloudError("the unit left the account")
            )
        if task := self._hold_tasks.get(device_serial):
            task.cancel()

    def describe_hold(self, device_serial: str) -> dict[str, Any] | None:
        """For diagnostics."""
        if (hold := self._holds.get(device_serial)) is None:
            return None
        return {
            **hold.describe(self._hold_clock()),
            "waiting": [dict(c.commands) for c in self._held(device_serial)],
        }

    @callback
    def _cut_off(self, device_serial: str, batch: list[PendingCommand]) -> None:
        """The request was cut off before an answer: keep showing its commands
        until a read shows them or their window ends, as uncertain."""
        now = self.hass.loop.time()
        for command in batch:
            if command.state == IN_FLIGHT:
                command.accept(now)
                command.uncertain = True
        if not self._in_queue(device_serial, batch):
            return  # The unit left the account while it was out: nothing else to do.
        modes = [c.commands["operationMode"] for c in batch if "operationMode" in c.commands]
        if modes and modes[-1] == "off":
            for waiting in self.pending.get(device_serial, []):
                if waiting.state == QUEUED:
                    waiting.was = None  # An off may be this one.
        # Whatever the unit holds now is unknown: a repair could undo a command
        # that did arrive.
        self._end_check(device_serial, "a request was cut off")
        if (hold := self._holds.get(device_serial)) is not None:
            hold.judged = False  # Nobody judged the unit: older setpoints stay covered.
        # It may have arrived, and be applied late like any other.
        self._note_sent_setpoints(
            device_serial,
            {key: value for c in batch for key, value in c.commands.items()},
            self.devices.get(device_serial, {}),
            uncertain=True,
        )
        self._reschedule_window(device_serial)
        self.async_update_listeners()

    @callback
    def _refuse(
        self, device_serial: str, commands: list[PendingCommand], err: BaseException
    ) -> None:
        """Drop commands the cloud did not take; each caller raises the error.

        The reconnect guard was told their values when they were asked for; it
        goes back to what the unit holds for each key no newer command sets.
        """
        for command in commands:
            command.error = err
            command.state = REFUSED
            if command.held:
                # Its caller was told it succeeded.
                _LOGGER.warning(
                    "%s (%s): %s, held behind an earlier command, was not sent: %s",
                    self._unit_name(device_serial), device_serial, command.commands, err,
                )
        self._drop_pending(device_serial, commands)
        self._unlearn(device_serial, commands)
        self.async_update_listeners()

    def _unlearn(self, device_serial: str, commands: list[PendingCommand]) -> None:
        """Commands that will never go out (refused, or dropped with their caller
        before they were sent): the reconnect guard was told their values when
        they were asked for, and goes back, for each key, to the newest command
        still to go out that sets it, else to what the unit holds."""
        if (guard := self._guards.get(device_serial)) is None:
            return
        # A settle repair never told the guard anything.
        keys = {
            key for command in commands if command.repair is None
            for key in command.commands
        }
        if not keys:
            return
        record = self.accepted_state(device_serial, settled=False)
        for command in self.pending.get(device_serial, []):
            if command.state != SENT and command.repair is None:
                command.apply(record)
        guard.refused(keys, record)

    async def _send_to_a_unit_turning_on(
        self,
        device_serial: str,
        request: dict[str, Any],
        still_wanted: Callable[[], Awaitable[bool]],
    ) -> Any:
        """Send, and again while the cloud refuses it because the unit was off a moment
        ago. A request that names a mode is never refused for that. It turns nothing on:
        a unit that someone turned off stays off, and the refusal stands."""
        loop = self.hass.loop
        while True:
            try:
                return await self._send_with_reauth(device_serial, request, still_wanted)
            except KumoCloudRefusedError:
                again = loop.time() + MIN_SEND_GAP
                until = self._turned_on.get(device_serial, -math.inf) + TURNING_ON
                if "operationMode" in request or again > until:
                    raise
                _LOGGER.debug("%s refused %s: trying again", device_serial, request)
                while loop.time() < again:
                    await asyncio.sleep(0.5)
                    if (
                        self._shut_down
                        or self._mode_waits(device_serial)
                        or not self._zone_has(device_serial)
                    ):
                        raise

    async def _send_with_reauth(
        self,
        device_serial: str,
        commands: dict[str, Any],
        still_wanted: Callable[[], Awaitable[bool]],
    ) -> Any:
        """Send, and once more after getting a new token if the cloud answers 401.

        The new token comes from the refresh token, or from a new login if the
        cloud refuses that too (_reauthenticate).
        """
        try:
            return await self.api.send_command(device_serial, commands, still_wanted)
        except KumoCloudAuthError as err:
            _LOGGER.debug("Command rejected (%s); re-authenticating", err)
        await self._reauthenticate()
        if self._shut_down:
            # The cloud refused the first try; no new request after shutdown.
            raise KumoCloudError(f"Not sending to {device_serial}: shutting down")
        return await self.api.send_command(device_serial, commands, still_wanted)

    async def async_shutdown(self) -> None:
        """Cancel the pending-command windows and the availability timers."""
        self._shut_down = True
        self.api.closed = True
        for cancel in self._windows.values():
            cancel()
        self._windows = {}
        for cancel in self._echo_timers.values():
            cancel()
        self._echo_timers = {}
        self._echoes = {}
        for cancel in self._expiry_timers.values():
            cancel()
        self._expiry_timers = {}
        for device_serial in list(self._checks):
            self._end_check(device_serial, None)
        # Every task that can still send or read ends here, before the entry is gone: a
        # request not out yet is refused, one that is out is cut off (_deliver).
        tasks = [
            *self._check_tasks.values(), *self._hold_tasks.values(),
            *self._deliveries.values(), *self._read_back_tasks,
        ]
        for task in tasks:
            task.cancel()
        self._check_tasks = {}
        for device_serial in list(self._hold_tasks):
            if held := self._held(device_serial):
                self._refuse(device_serial, held, KumoCloudError("shutting down"))
        if running := [task for task in tasks if not task.done()]:
            _, left = await asyncio.wait(running, timeout=SHUTDOWN_WAIT)
            if left:
                _LOGGER.warning("%d command tasks did not end at shutdown", len(left))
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
        self._read_at[device_serial] = read_from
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
        updated_at = _parse_updated_at(raw.get("updatedAt"))
        if (check := self._checks.get(device_serial)) is not None and all(
            # A push that beat this read knows better.
            kept.get(key) == raw.get(key) for key in ("operationMode", "power")
        ):
            if check.watch_copy(raw, updated_at, started) and not any(
                # Unless it can be the cloud's copy of a mode of ours: one whose request
                # went out (or may have), and the mode the record shows. A repair still
                # at its last look, or a mode cut off for another, has no copy there.
                (c.uncertain or (c.state == IN_FLIGHT and c.posted))
                and _copy_of(c, raw)
                for c in self.pending.get(device_serial, [])
            ):
                # A newer mode from elsewhere: the check, its repair and what it keeps
                # shown end together. What the unit does next is that command's.
                self._end_check(device_serial, "a newer mode was chosen elsewhere")
                self._forget_shown(device_serial)
        # Only a read ends an echo, by its own fields: a push can carry a new updatedAt
        # without the value, and never says what the unit has not taken yet.
        echoes = self._echoes.get(device_serial, {})
        # And by the record kept, where a newer push may have won.
        for key in [
            k for k, e in echoes.items()
            if e.reported(k, raw, updated_at) and e.shown_in(k, kept)
        ]:
            del echoes[key]
        self._clear_shown(device_serial, shown, kept, read_from, updated_at)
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
        check = self._checks.get(device_serial)
        if check and pushed_at is None and changes.keys() & {"operationMode", "power"}:
            check.mode_pushed(dt_util.utcnow())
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
            self._joined.pop(gone, None)
            self._forget_unit_hold(gone)
            del self.devices[gone]
            self.pending.pop(gone, None)
            self._echoes.pop(gone, None)
            self._recent.pop(gone, None)
            self._arm_echoes(gone)
            self._reschedule_window(gone)
            self._field_stamps.pop(gone, None)
            self._last_read.pop(gone, None)
            self._read_at.pop(gone, None)
            self._guards.pop(gone, None)
            self._end_check(gone, None)
            self._last_auto.pop(gone, None)
            self._carried.pop(gone, None)
            self._other_mode.pop(gone, None)
            if task := self._check_tasks.pop(gone, None):
                task.cancel()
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
            member = self._membership(device_serial)
            device_detail = await self.api.get_device_details(device_serial, once=True)
            if not self._zone_has(device_serial) or self._joined.get(device_serial) is not member:
                # The unit left the zone list while the request was out; keeping
                # the answer would bring it back, or give it to the unit that came
                # back under the same serial.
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

    @property
    def accepted_data(self) -> dict[str, Any]:
        """The unit's newest report with only its trusted accepted commands applied."""
        return self.coordinator.accepted_state(self.device_serial)

    @property
    def undecided_keys(self) -> set[str]:
        """Keys of commands not known to hold yet; see coordinator.undecided_keys."""
        return self.coordinator.undecided_keys(self.device_serial)

    @property
    def meant_off(self) -> bool:
        """An off just sent is still being checked (coordinator.meant_off)."""
        return self.coordinator.meant_off(self.device_serial)

    async def send_command(
        self, commands: dict[str, Any], preserve: Collection[str] = ()
    ) -> None:
        """Send a command to the unit; see KumoCloudDataUpdateCoordinator.async_send."""
        await self.coordinator.async_send(self.device_serial, commands, preserve)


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

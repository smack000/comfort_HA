"""Put a unit back as it was when a cloud reconnect changed it. No HA imports.

Seen at Austin 2026-12-18: Living and Kitchen and Second Floor went
connected=false at 11:44 CT, the cloud served placeholder records for them from
11:49, and the first real records (11:50:27 and 11:52:56) showed heat, not the
auto (heat_cool) they were in before. Nothing had sent a command. They stayed in
heat until a schedule set heat_cool at 17:30. On 2026-12-14 13:21 Primary
Bedroom came back from a 2 minute drop in heat with spCool 23 instead of 24.

A unit is watched from the first sign of a reconnect: a record the cloud marks
connected=false, or a placeholder record. The first real report after the
reconnect decides, once: a different mode is set back, with the setpoints from
before (as Home Assistant sends every mode); setpoints that moved alone are set
back alone. Times are the caller's clock when a record is seen; the cloud's
updatedAt only orders records.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .pending import AUTO_MODES, SETPOINT_TOLERANCE

# A reconnect more than this long after the last real report is not put back:
# the wall remote works while the adapter is offline, and a mode set then is a
# real change. An outage of unknown length (Home Assistant could not poll)
# counts as long.
OUTAGE_CAP = 20 * 60
# The report that decides must come within this long of the reconnect.
DECIDE_WINDOW = 10 * 60
# A report as before ends the watch this long after it, not at once: the
# cloud's own record can come back before the adapter's.
SETTLE = 120
# An older updatedAt than one already taken is ignored, unless that one was
# taken this long ago: the cloud can roll a record back (as FieldStamp).
ORDER_RESET = 300
# Modes this integration sends; anything else is never put back or compared.
KNOWN_MODES = ("off", "auto", "heat", "cool", "dry", "vent")
SETPOINTS = ("spHeat", "spCool")


def _mode(operation_mode: Any) -> str | None:
    if operation_mode in AUTO_MODES:
        return "auto"
    return operation_mode if operation_mode in KNOWN_MODES else None


def commanded_mode(record: dict[str, Any]) -> str | None:
    """The mode a report shows, as the operationMode that sets it.

    off for power 0, auto for the auto stages. None unless the report itself
    carries power and, when running, operationMode: a push may carry one
    without the other, and the held power can belong to before the reconnect.
    """
    power = record.get("power")
    if power is None:
        return None
    if power == 0:
        return "off"
    return _mode(record.get("operationMode"))


def setpoints(record: dict[str, Any]) -> dict[str, Any]:
    """The record's spHeat and spCool that are numbers."""
    return {
        key: record[key]
        for key in SETPOINTS
        if isinstance(record.get(key), (int, float)) and not isinstance(record[key], bool)
    }


def describe(values: dict[str, Any]) -> str:
    """mode (spHeat x, spCool y), for the log."""
    shown = ", ".join(f"{key} {values[key]:g}" for key in SETPOINTS if key in values)
    return f"{values.get('mode')} ({shown})" if shown else str(values.get("mode"))


def _moved(shown: dict[str, Any], target: dict[str, Any]) -> bool:
    return any(
        key in shown
        and key in target
        and abs(shown[key] - target[key]) > SETPOINT_TOLERANCE
        for key in SETPOINTS
    )


@dataclass
class Restore:
    """What to send back, and why."""

    payload: dict[str, Any]
    shown: dict[str, Any]  # mode and setpoints the deciding report showed
    before: dict[str, Any]  # mode and setpoints the unit is put back to


@dataclass
class Step:
    """The outcome of one record: a restore, and notes for the debug log."""

    restore: Restore | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class _Watch:
    target: dict[str, Any]  # mode, spHeat, spCool to put back
    outage_from: float  # the last real report before the first sign
    # A deciding report must be newer than every sign and every earlier report.
    bar: datetime | None
    reconnected: float | None = None
    settle_until: float | None = None
    # Once reconnected, a flagged record no longer sets the target.
    ever_reconnected: bool = False


@dataclass
class ReconnectGuard:
    """One unit: what it is meant to be in, and the reconnect watched, if any."""

    # mode / spHeat / spCool from the newest real reports and commands.
    known: dict[str, Any] = field(default_factory=dict)
    newest: datetime | None = None  # newest updatedAt taken
    newest_at: float = 0.0
    last_real: float | None = None
    # A sign starts a watch only after a real report since the last watch:
    # the same outage's records never start a second one.
    armed: bool = True
    watch: _Watch | None = None

    def observe(
        self,
        record: dict[str, Any],
        *,
        placeholder: bool,
        updated_at: datetime | None,
        now: float,
        locked: frozenset[str] | set[str] = frozenset(),
        reporting: bool = False,
    ) -> Step:
        """Take one read or push.

        `locked` names the known values ("mode", "spHeat", "spCool") a
        pending command covers: a report does not overwrite those.
        `reporting` says a connected=False record was written by the unit
        after the disconnect (the cloud flags working units too): its values
        are real, though it is still a sign.
        """
        step = Step()
        before = self.newest
        if updated_at is not None:
            if (
                before is not None
                and updated_at < before
                and now - self.newest_at <= ORDER_RESET
            ):
                return step  # Older than a record already taken.
            self.newest, self.newest_at = updated_at, now
        self._expire(now, step)
        dropped = record.get("connected") is False
        if placeholder or dropped:
            if dropped and reporting and not placeholder:
                self._reporting(record, now, locked)
            self._sign(dropped, before, updated_at, now, step)
            return step
        if self.watch is not None:
            self._judge(record, updated_at, now, locked, step)
            if step.restore is not None or self.watch is not None:
                return step
            # The watch ended with nothing sent: this report is taken as is.
        self._take(record, now, locked)
        return step

    def commanded(self, commands: dict[str, Any]) -> str | None:
        """A command is being sent: that is what the unit is meant to be in.

        Returns a note for the debug log when it ends a watch.
        """
        values: dict[str, Any] = setpoints(commands)
        if (mode := _mode(commands.get("operationMode"))) is not None:
            values["mode"] = mode
        self.known.update(values)
        watch = self.watch
        if watch is None:
            return None
        if not values:
            return None  # Fan or vane: nothing the watch puts back.
        if watch.settle_until is not None:
            # The unit already reported back as before: the command is the
            # pending-command code's to show, and a lagging read must not
            # look like the reconnect undoing it.
            self.watch = None
            self.armed = True
            return "stopped watching, nothing sent: a command after it reported back"
        watch.target.update(values)
        return None

    def refused(self, keys: Collection[str], record: dict[str, Any]) -> None:
        """Commands told to `commanded` were refused: back to what the unit holds.

        `keys` are the refused commands' keys that no newer command sets;
        `record` is what the unit holds with its accepted commands applied. A
        value it does not have is forgotten rather than kept as refused.
        """
        names = {key for key in SETPOINTS if key in keys}
        if "operationMode" in keys or "power" in keys:
            names.add("mode")
        values = self._values(record)
        if self.watch is not None and "mode" in names and "mode" not in values:
            # Nothing known to put back: a watch needs a mode to decide.
            self.watch = None
            self.armed = True
        targets = [self.known] + ([self.watch.target] if self.watch is not None else [])
        for name in names:
            for target in targets:
                if name in values:
                    target[name] = values[name]
                else:
                    target.pop(name, None)

    # ---- internals ----------------------------------------------------------

    @staticmethod
    def _values(record: dict[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = setpoints(record)
        if (mode := commanded_mode(record)) is not None:
            values["mode"] = mode
        return values

    def _remember(self, record: dict[str, Any], locked: frozenset[str] | set[str]) -> None:
        self.known.update(
            {k: v for k, v in self._values(record).items() if k not in locked}
        )

    def _take(
        self, record: dict[str, Any], now: float, locked: frozenset[str] | set[str]
    ) -> None:
        self._remember(record, locked)
        if commanded_mode(record) is not None:
            # Only a report with a mode shows the unit working: a status push
            # or a lone field must not re-arm the guard or restart the clock.
            self.last_real = now
            self.armed = True

    def _reporting(
        self, record: dict[str, Any], now: float, locked: frozenset[str] | set[str]
    ) -> None:
        """A flagged-disconnected unit that still reports: follow it."""
        watch = self.watch
        if watch is None:
            self._take(record, now, locked)
        elif commanded_mode(record) is not None and not watch.ever_reconnected:
            # Before the reconnect only (decision 10): after it, what the unit
            # reports is what the watch judges, not what it puts back.
            self._remember(record, locked)
            watch.target.update(
                {k: v for k, v in self._values(record).items() if k not in locked}
            )
            watch.outage_from = now
            self.last_real = now

    def _sign(
        self,
        dropped: bool,
        before: datetime | None,
        updated_at: datetime | None,
        now: float,
        step: Step,
    ) -> None:
        watch = self.watch
        if watch is None:
            if not self.armed or self.last_real is None or "mode" not in self.known:
                return
            stamps = [stamp for stamp in (before, updated_at) if stamp is not None]
            watch = self.watch = _Watch(
                target=dict(self.known),
                outage_from=self.last_real,
                bar=max(stamps) if stamps else None,
            )
            self.armed = False
            step.notes.append(
                f"watching through a cloud reconnect; before: {describe(watch.target)}"
            )
            newer = True
        else:
            newer = updated_at is not None and (watch.bar is None or updated_at > watch.bar)
            if newer:
                watch.bar = updated_at
        # Only a drop, or a placeholder newer than every record taken (the
        # report as before included), means the reconnect was not over.
        if watch.settle_until is not None and (
            dropped or (updated_at is not None and (before is None or updated_at > before))
        ):
            watch.settle_until = None
            step.notes.append("a new sign of the reconnect: not settled yet")
        if dropped:
            if watch.reconnected is not None:
                watch.reconnected = None
                step.notes.append("dropped again")
        elif watch.reconnected is None:
            self._reconnect(now, step)

    def _expire(self, now: float, step: Step) -> None:
        """End a watch whose time is over, before taking the next record.

        Settled first: its deadline can be the window's end too, and a unit
        that reported back as before re-arms the guard for a new drop.
        """
        watch = self.watch
        if watch is None:
            return
        if watch.settle_until is not None and now >= watch.settle_until:
            self._end("back as before", step, settled=True)
        elif watch.reconnected is not None and now - watch.reconnected > DECIDE_WINDOW:
            self._end(f"no report within {DECIDE_WINDOW // 60} min of the reconnect", step)

    def _reconnect(self, now: float, step: Step) -> None:
        watch = self.watch
        assert watch is not None
        watch.reconnected = now
        watch.ever_reconnected = True
        step.notes.append("reconnected")
        if now - watch.outage_from > OUTAGE_CAP:
            self._end(
                f"reconnected over {OUTAGE_CAP // 60} min after the last real report",
                step,
            )

    def _judge(
        self,
        record: dict[str, Any],
        updated_at: datetime | None,
        now: float,
        locked: frozenset[str] | set[str],
        step: Step,
    ) -> None:
        watch = self.watch
        assert watch is not None
        if watch.reconnected is None:
            if record.get("connected") is not True:
                return  # Fields alone, from a unit still marked disconnected.
            self._reconnect(now, step)
            if self.watch is None:
                return
        if updated_at is None or (watch.bar is not None and updated_at <= watch.bar):
            # Unordered, or the cloud's record from before the reconnect.
            if commanded_mode(record) is not None:
                self.last_real = now
            return
        self._remember(record, locked)
        mode = commanded_mode(record)
        if mode is None:
            return  # A report without a mode neither decides nor counts.
        self.last_real = now
        shown: dict[str, Any] = {"mode": mode, **setpoints(record)}
        target = watch.target
        if mode != target["mode"]:
            payload: dict[str, Any] = {"operationMode": target["mode"]}
            if target["mode"] != "off":
                payload.update(setpoints(target))
        elif target["mode"] != "off" and _moved(shown, target):
            payload = setpoints(target)
        else:
            if watch.settle_until is None:
                assert watch.reconnected is not None
                watch.settle_until = min(now + SETTLE, watch.reconnected + DECIDE_WINDOW)
                step.notes.append("back as before; watching a little longer")
            return
        self.watch = None
        step.restore = Restore(payload, shown, dict(target))

    def _end(self, why: str, step: Step, *, settled: bool = False) -> None:
        self.watch = None
        if settled:
            self.armed = True  # It reported back as before: a new drop is new.
        step.notes.append(f"stopped watching, nothing sent: {why}")

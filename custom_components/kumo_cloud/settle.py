"""Catch a heat_cool setpoint command the adapter dropped. No Home Assistant imports.

In heat_cool the Kumo adapter keeps its own copy of the two setpoints. After a
command it can send a late report, up to about 100 s after the last send, with
setpoints from before it; usually the next report fixes it, but sometimes that
stale report is the last one and the unit stays on the old values. A stale report
moves updatedAt like any other, so nothing in it marks it stale
(docs/cloud-behavior.md). The only way to catch it is to read the unit once the
reports have settled and compare.

A UnitCheck follows one unit from a command with explicit setpoints until a read
well after the last send shows them, or shows something else:

- a setpoint back on a value from before (one held before the first send, one
  sent and then replaced, or the setpoints the unit last had in auto) is LOST,
  and the command is sent again, a limited number of times;
- any other value is another controller's (the Comfort app, a wall remote): that
  key leaves the check and is never sent again.

Someone who sets a unit back to a value Home Assistant sent in the last minutes
looks exactly like a lost command and is overridden. No field of the record
separates the two.

The late application can also undo a mode command, off included: off sent 25 s
after a heat_cool setpoint command was reported, and 40 s later the unit was
running again, in cool, on that command's setpoints (Austin 2026-12-21). So a mode
command close behind a heat_cool one gets a check too (`mode`), read once the late
application is no longer possible, and the mode is sent again once. Someone who
changes the mode elsewhere within that time, on the same setpoints, is overridden.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .pending import SETPOINT_TOLERANCE
from .reconnect import SETPOINTS, commanded_mode, setpoints

# Read the unit this long after the last accepted send: the latest stale report
# seen came 99 s after it (about 120 trials), and the Austin logs show one at 107 s.
CHECK_DELAY = 180
# A busy unit (a command waiting or out, a reconnect being watched): look again.
BUSY_DELAY = 30
# A read that failed or showed no report newer than the send: try again.
RETRY_DELAY = 60
MAX_RETRIES = 2
MAX_RESENDS = 2
# A check ends this long after it started, whatever happened.
DEADLINE = 15 * 60
# Values kept per key that a stale report may bring back.
MAX_STALE = 6
AUTO_STAGES = ("autoHeat", "autoCool")
# How long after a heat_cool command it may still undo a mode command: the latest
# late application seen came 107 s after its send.
LATE_WINDOW = 120
# A mode command is read this long after the last late application can have come,
# and not sooner after the command itself.
MODE_MARGIN = 5
MODE_DELAY_MIN = 30

OK = "ok"
LOST = "lost"
WAIT = "wait"
END = "end"


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(a: float, b: float) -> bool:
    return not abs(float(a) - float(b)) > SETPOINT_TOLERANCE


@dataclass
class Verdict:
    result: str
    # Keys found on a third value: they left the check.
    foreign: dict[str, Any] = field(default_factory=dict)
    # Keys found back on a stale value, with that value.
    lost: dict[str, Any] = field(default_factory=dict)
    # Keys found on their target.
    ok: set[str] = field(default_factory=set)
    # The mode a repair sends along; None in heat_cool, where only setpoints go.
    mode: str | None = None

    def payload(self, target: dict[str, float]) -> dict[str, Any]:
        """What a repair sends: the targets of keys seen lost or right, never
        a key seen elsewhere or not seen (another controller may hold it)."""
        found = {k: value for k, value in target.items() if k in self.lost or k in self.ok}
        return found if self.mode is None else {"operationMode": self.mode, **found}


@dataclass(eq=False)
class UnitCheck:
    """One unit's check. Compared by identity: a newer check is another object."""

    started: float
    target: dict[str, float] = field(default_factory=dict)
    stale: dict[str, list[float]] = field(default_factory=dict)
    # The record's updatedAt when the newest send went out; a report must be
    # newer than this to say anything about the unit.
    report_stamp: datetime | None = None
    generation: int = 0
    resends: int = 0
    retries: int = 0
    # Bumped each time the check's timer is armed: a read started before is
    # not this check's to judge any more.
    arm: int = 0
    # The mode sent close behind a heat_cool command, when that is what is checked
    # (never "auto"), and until when that command may still be applied late.
    mode: str | None = None
    late_until: float = 0.0

    def sent(
        self,
        explicit: dict[str, Any],
        before: dict[str, Any],
        stamp: datetime | None,
        last_auto: dict[str, Any] | None = None,
    ) -> None:
        """A user send with explicit setpoints went out (accepted by the cloud).

        `before` is what the unit held when the send went out; `last_auto` the
        setpoints of its last report in auto, given only when it was not in auto.
        A replaced target becomes a value a stale report may bring back.
        """
        first = not self.target
        for key in SETPOINTS:
            value = explicit.get(key)
            if not _number(value):
                continue
            old = self.target.get(key)
            self.target[key] = float(value)
            self.stale[key] = [v for v in self.stale.get(key, []) if not _same(v, value)]
            if old is not None:
                self._add_stale(key, old)
            else:
                # The key's first target in this check: what the unit held.
                sources = [before, last_auto] if first and last_auto else [before]
                for source in sources:
                    if _number(source.get(key)):
                        self._add_stale(key, source[key])
        self.generation += 1
        self.resends = 0
        self.retries = 0
        self.report_stamp = stamp

    def resent(self, stamp: datetime | None) -> None:
        """A repair, or a send without setpoints, went out: wait for its reports."""
        self.report_stamp = stamp
        self.retries = 0

    def add_stale(self, values: dict[str, Any]) -> None:
        """Setpoints a stale report may bring back, for keys the check follows."""
        for key, value in values.items():
            if key in self.target and _number(value):
                self._add_stale(key, value)

    def _add_stale(self, key: str, value: Any) -> None:
        target = self.target.get(key)
        values = self.stale.setdefault(key, [])
        if any(_same(v, value) for v in values):
            return
        if target is not None and _same(target, value):
            return
        values.append(float(value))
        if len(values) > MAX_STALE:
            # The first is what the unit held before the check: kept.
            del values[1]

    def is_stale(self, key: str, value: Any) -> bool:
        return _number(value) and any(_same(v, value) for v in self.stale.get(key, []))

    def judge(self, record: dict[str, Any], updated_at: datetime | None) -> Verdict:
        """Judge a read of the unit taken once its reports should have settled."""
        if updated_at is None or (
            self.report_stamp is not None and updated_at <= self.report_stamp
        ):
            # No adapter report since the send: the record is our own echo.
            return Verdict(WAIT)
        mode = commanded_mode(record)
        if mode is None:
            return Verdict(WAIT)
        if self.mode is not None:
            return self._judge_mode(record, mode)
        if mode != "auto":
            # Someone changed the mode; setpoints mean something else now.
            return Verdict(END)
        real = record.get("realValues")
        if record.get("operationMode") not in AUTO_STAGES or (
            isinstance(real, dict) and any(key in real for key in self.target)
        ):
            # A command's echo ("auto"), or a setpoint the unit has not taken
            # yet: what is shown is a command, not what the unit holds.
            return Verdict(WAIT)
        verdict = Verdict(OK)
        unknown = False
        for key, target in list(self.target.items()):
            value = record.get(key)
            if not _number(value):
                unknown = True
            elif _same(value, target):
                verdict.ok.add(key)
            elif self.is_stale(key, value):
                verdict.lost[key] = value
            else:
                verdict.foreign[key] = value
                del self.target[key]
                self.stale.pop(key, None)
        if not self.target:
            verdict.result = END
        elif verdict.lost:
            verdict.result = LOST
        elif unknown:
            verdict.result = WAIT
        return verdict

    def _judge_mode(self, record: dict[str, Any], mode: str) -> Verdict:
        """Judge a read after a mode command: did a late heat_cool command undo it?"""
        real = record.get("realValues")
        if isinstance(real, dict) and any(
            key in real for key in (*self.target, "operationMode", "power")
        ):
            return Verdict(WAIT)
        held = {key: record[key] for key in self.target if _number(record.get(key))}
        verdict = Verdict(OK, mode=self.mode)
        if mode != self.mode:
            # After off the unit came back as "cool", the stage it had in heat_cool.
            if mode not in ("auto", "cool", "heat") or not all(
                self.is_stale(key, value) or _same(value, self.target[key])
                for key, value in held.items()
            ):
                return Verdict(END)  # Someone else's change.
            verdict.lost["operationMode"] = record.get("operationMode")
        for key, value in held.items():
            if _same(value, self.target[key]):
                verdict.ok.add(key)
            elif self.is_stale(key, value):
                verdict.lost[key] = value
            else:
                verdict.foreign[key] = value
                del self.target[key]
                self.stale.pop(key, None)
        if verdict.lost:
            verdict.result = LOST
        return verdict

    def overlay(self, record: dict[str, Any], busy: set[str]) -> None:
        """Show the target for a setpoint whose held value is a stale one.

        For deciding and for preserved keys: a mode command must carry the
        setpoints the unit was told, not a stale report's. Not for keys a
        pending command sets (`busy`): those are newer intent.
        """
        if self.mode is None and commanded_mode(record) != "auto":
            return  # Setpoints of another mode mean something else.
        for key, target in self.target.items():
            if key not in busy and self.is_stale(key, record.get(key)):
                record[key] = target

    def describe(self) -> dict[str, Any]:
        """For diagnostics."""
        return {
            "mode": self.mode,
            "target": dict(self.target),
            "stale": {key: list(values) for key, values in self.stale.items()},
            "report_stamp": self.report_stamp.isoformat() if self.report_stamp else None,
            "generation": self.generation,
            "resends": self.resends,
            "retries": self.retries,
        }


def explicit_setpoints(commands: dict[str, Any], preserve: frozenset[str]) -> dict[str, Any]:
    """The setpoints a call asked for, not ones carried along to keep them."""
    return {
        key: value
        for key, value in commands.items()
        if key in SETPOINTS and key not in preserve and _number(value)
    }


def auto_setpoints(record: dict[str, Any]) -> dict[str, Any] | None:
    """The setpoints of an adapter report while the unit runs in auto, else None.

    Only the adapter reports the stage (autoHeat, autoCool); the cloud's echo of
    a command says "auto", and is not a report.
    """
    if record.get("power") != 1 or record.get("operationMode") not in AUTO_STAGES:
        return None
    return setpoints(record) or None

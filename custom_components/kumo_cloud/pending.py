"""One pending command and how a report shows it. No Home Assistant imports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# Setpoints are stored at 0.5 C steps; a report within this shows the command.
SETPOINT_TOLERANCE = 0.26
AUTO_MODES = ("auto", "autoCool", "autoHeat")

QUEUED = "queued"
IN_FLIGHT = "in_flight"
SENT = "sent"
REFUSED = "refused"  # the cloud did not take it; `error` says why


@dataclass(eq=False)
class PendingCommand:
    """One call's commands for one unit. Compared by identity."""

    commands: dict[str, Any]
    # Keys to keep at what the unit holds, not to change: their values are
    # read from the accepted state when the request is built, and only then
    # added to `commands` (a value copied when the call is made can belong to a
    # command the cloud then refuses). Never one the call sets itself, so what it
    # asked for is always `commands` without them (`asked_for`): each build of a
    # request takes the kept values out first and reads them again.
    preserve: frozenset[str] = frozenset()
    state: str = QUEUED
    # loop.time() when the cloud accepted it (or its request was cut off); the
    # window runs from here. Set exactly when state becomes SENT.
    accepted_at: float = 0.0
    error: BaseException | None = None
    # Its request was cut off before an answer (the entry unloaded, Home
    # Assistant stopped): shown until a read shows it or its window ends, but
    # never taken as what the unit holds.
    uncertain: bool = False
    # loop.time() when its window ended, None while it runs. Once set, the read
    # before it is dropped is out: it no longer sets when the unit's next window
    # ends, and only a read started after this may drop it unshown.
    window_over_at: float | None = None
    # For a command the settle check sends again (settle.py): the check and its
    # generation when the repair was decided. None for a caller's command.
    repair: Any = None
    # When it was asked for, by the cloud's clock (epoch seconds). None if not known.
    asked: float | None = None
    # loop.time() then, and the mode the unit was told to be in: a mode Home Assistant sent
    # before this one goes out replaces it. None if not known.
    called: float = 0.0
    was: str | None = None
    # For setpoints asked for without a mode: the mode the entity showed then, which they
    # are meant for, and the one the unit was told to be in, None if that was undecided.
    meant_for: str | None = None
    told: str | None = None
    # Waiting for the unit to confirm the setpoints sent before it (hold.py), and still
    # True once released. Its caller was already told it succeeded: a failure is only
    # logged.
    held: bool = False
    # The record's updatedAt when its request went out: only a newer report is the
    # unit's. None if the record had none.
    stamp: datetime | None = None
    # What was shown for the keys to preserve when a mode change was asked for: for
    # showing only, and only until the request is built.
    kept: dict[str, Any] = field(default_factory=dict)
    # For setpoints: the values the unit had, or reported in heat_cool in the 15 minutes
    # before, when they were asked for. Such a value seen while they are held is never
    # taken for a change made elsewhere since.
    had: dict[str, list[Any]] = field(default_factory=dict)
    # Held, and out to the cloud, when a report showed setpoints changed elsewhere: it
    # does not go out (the request's last look before the POST sees this), and is no
    # longer shown.
    set_elsewhere: bool = False
    # Its request passed its last look before a POST: the cloud may have it, and its
    # copy in the record can be this command's.
    posted: bool = False
    # The operationMode that POST carried (None: none): a later command in the same
    # request can have replaced this one's. Only that mode can have a copy in the record.
    posted_mode: str | None = None

    def asked_for(self) -> dict[str, Any]:
        """What the call itself set: its commands without the values kept for it."""
        return {k: v for k, v in self.commands.items() if k not in self.preserve}

    def accept(self, now: float) -> None:
        self.state = SENT
        self.accepted_at = now

    def apply(self, record: dict[str, Any]) -> None:
        """Change a report to show these commands done."""
        apply_values(record, self.commands)

    def show(self, record: dict[str, Any]) -> None:
        """Change a report to what the entities show for this command."""
        record.update(self.kept)
        self.apply(record)

    def shown_by(self, report: dict[str, Any], keys: set[str]) -> bool:
        """Whether a report shows these commands done, judged on `keys` only."""
        return all(
            _shows(report, key, value)
            for key, value in self.commands.items()
            if key in keys
        )


def apply_values(record: dict[str, Any], values: dict[str, Any]) -> None:
    """Change a record to show these values."""
    record.update(values)
    mode = values.get("operationMode")
    if mode is not None and "power" not in values:
        # The cloud reports off as power 0; any other mode means on.
        record["power"] = 0 if mode == "off" else 1


@dataclass
class Echo:
    """A value sent, that reads show so far only as the cloud's copy of the command.

    The cloud writes a command into the unit's record at once. The unit's next report
    can still be from before it, and the entity would jump back. So the value stays
    shown until the unit reports it, or until `until`: a command that changes nothing
    may get no report, and must not hide a change made elsewhere for long. For
    showing only: nothing that is sent, or decided about the unit, uses it.
    """

    value: Any
    until: float  # loop.time()
    stamp: datetime | None  # The record's updatedAt before the command went out.

    def reported(self, key: str, record: dict[str, Any], updated_at: datetime | None) -> bool:
        """Whether a record holds the unit's own report of the value."""
        return self.shown_in(key, record) and not is_echo(
            key, record, updated_at, self.stamp
        )

    def shown_in(self, key: str, record: dict[str, Any]) -> bool:
        return _shows(record, key, self.value)


def is_echo(
    key: str,
    record: dict[str, Any],
    updated_at: datetime | None,
    stamp: datetime | None,
) -> bool:
    """Whether a record shows a key only as the cloud wrote it, not as reported.

    updatedAt moves with the unit's own reports only, and realValues keeps what the
    unit last had for a key it has not taken yet.
    """
    if stamp is not None and (updated_at is None or updated_at <= stamp):
        return True
    real = record.get("realValues")
    return isinstance(real, dict) and (
        key in real or (key == "operationMode" and "power" in real)
    )


def _shows(report: dict[str, Any], key: str, value: Any) -> bool:
    """Whether a report shows one commanded value."""
    reported = report.get(key)
    if key == "operationMode":
        if report.get("power") == 0:
            return value == "off"
        return reported in AUTO_MODES if value == "auto" else reported == value
    if isinstance(value, (int, float)) and isinstance(reported, (int, float)):
        return not abs(float(value) - float(reported)) > SETPOINT_TOLERANCE
    return reported == value


def _own_keys(
    command: PendingCommand,
    later: list[PendingCommand],
    reports: tuple[dict[str, Any], ...] = (),
) -> set[str]:
    """The keys of a command that no later accepted command sets again.

    Only these can show in a report: a value set again later is never shown
    and may never be reported (73 F while the card was dragged on to 74 F), so
    it must not hold the commands behind it. A later command whose request was
    cut off (uncertain) may never have reached the unit: it takes a key over
    only where every one of `reports` shows its value. Otherwise a lagging read
    could clear an accepted command it does not show.
    """
    keys = set(command.commands)
    for newer in later:
        if newer.state != SENT:
            continue
        if newer.uncertain:
            keys -= {
                key
                for key, value in newer.commands.items()
                if reports and all(_shows(report, key, value) for report in reports)
            }
        else:
            keys -= set(newer.commands)
    return keys

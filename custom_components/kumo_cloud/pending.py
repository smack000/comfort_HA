"""One pending command and how a report shows it. No Home Assistant imports."""

from __future__ import annotations

from dataclasses import dataclass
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
    # command the cloud then refuses).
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
    # Waiting for the unit to confirm the setpoints sent before it (hold.py).
    # Its caller was already told it succeeded: a failure is only logged.
    held: bool = False

    def accept(self, now: float) -> None:
        self.state = SENT
        self.accepted_at = now

    def apply(self, record: dict[str, Any]) -> None:
        """Change a report to show these commands done."""
        record.update(self.commands)
        mode = self.commands.get("operationMode")
        if mode is not None and "power" not in self.commands:
            # The cloud reports off as power 0; any other mode means on.
            record["power"] = 0 if mode == "off" else 1

    def shown_by(self, report: dict[str, Any], keys: set[str]) -> bool:
        """Whether a report shows these commands done, judged on `keys` only."""
        return all(
            _shows(report, key, value)
            for key, value in self.commands.items()
            if key in keys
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

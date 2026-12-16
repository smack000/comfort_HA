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
FAILED = "failed"


@dataclass(eq=False)
class PendingCommand:
    """One call's commands for one unit. Compared by identity."""

    commands: dict[str, Any]
    state: str = QUEUED
    # loop.time() when the cloud accepted it (or its sender was cancelled
    # mid-send); the window runs from here. Set exactly when state becomes SENT.
    accepted_at: float = 0.0
    error: BaseException | None = None
    # The caller was cancelled while another caller's send carried this command.
    abandoned: bool = False
    # Its window ended and the read before it is dropped is out; it no longer
    # sets when the unit's next window ends.
    window_over: bool = False
    # loop.time() when its window ended: only a read started after this may
    # drop it unshown.
    window_over_at: float = 0.0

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
        for key, value in self.commands.items():
            if key not in keys:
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

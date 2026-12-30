"""PendingCommand.shown_by: when a report shows a command done."""

from __future__ import annotations

import pytest

from custom_components.kumo_cloud.pending import PendingCommand


def shown(commands: dict, report: dict) -> bool:
    return PendingCommand(commands).shown_by(report, set(commands))


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        # The cloud reports off as power 0 and may leave the mode as it was.
        ({"operationMode": "cool", "power": 0}, True),
        ({"operationMode": "off", "power": 1}, True),
        ({"operationMode": "off", "power": 0}, True),
        ({"operationMode": "cool", "power": 1}, False),
        ({"operationMode": "cool"}, False),
    ],
)
def test_off_is_shown_by_power_zero_or_mode_off(report, expected):
    assert shown({"operationMode": "off"}, report) is expected


@pytest.mark.parametrize(
    ("mode", "reported"),
    [
        ("cool", "cool"),
        ("heat", "heat"),
        ("auto", "auto"),
        ("auto", "autoCool"),
        ("auto", "autoHeat"),
    ],
)
def test_a_mode_is_not_shown_while_the_unit_is_off(mode, reported):
    """power 0 with the commanded mode is the unit still off: the command is not done."""
    assert (
        shown({"operationMode": mode}, {"operationMode": reported, "power": 1}) is True
    )
    assert (
        shown({"operationMode": mode}, {"operationMode": reported, "power": 0}) is False
    )


@pytest.mark.parametrize("stage", ["autoCool", "autoHeat"])
def test_a_commanded_auto_stage_is_shown_by_that_stage(stage):
    """Only "auto" stands for its stages; a stage that is commanded is matched as it is."""
    assert shown({"operationMode": stage}, {"operationMode": stage, "power": 1}) is True
    assert shown({"operationMode": stage}, {"operationMode": "auto", "power": 1}) is False
    assert shown({"operationMode": stage}, {"operationMode": stage, "power": 0}) is False


def test_auto_is_shown_by_its_sub_states_only():
    assert (
        shown({"operationMode": "auto"}, {"operationMode": "cool", "power": 1}) is False
    )
    assert (
        shown({"operationMode": "cool"}, {"operationMode": "autoCool", "power": 1})
        is False
    )


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (22.0, True),
        (22.25, True),
        (21.75, True),
        (22.255, True),
        (22.265, False),
        (22.5, False),
        (21.5, False),
        (22.3, False),
    ],
)
def test_setpoint_is_shown_within_a_quarter_degree(reported, expected):
    """Setpoints are stored at 0.5 C steps: 0.25 off is the same step, 0.5 off is the next."""
    assert shown({"spCool": 22.0}, {"spCool": reported}) is expected


def test_setpoint_int_and_float_compare_as_numbers():
    assert shown({"spHeat": 20}, {"spHeat": 20.0}) is True
    # Within the tolerance, not only when equal, whichever side is the int.
    assert shown({"spHeat": 20}, {"spHeat": 20.255}) is True
    assert shown({"spHeat": 20.255}, {"spHeat": 20}) is True
    assert shown({"spHeat": 20}, {"spHeat": 20.265}) is False
    assert shown({"spHeat": 20.265}, {"spHeat": 20}) is False
    assert shown({"spHeat": 20.0}, {"spHeat": None}) is False


def test_other_values_must_match_exactly():
    assert shown({"fanSpeed": "quiet"}, {"fanSpeed": "quiet"}) is True
    assert shown({"fanSpeed": "quiet"}, {"fanSpeed": "auto"}) is False
    assert shown({"fanSpeed": "quiet"}, {}) is False


def test_a_copy_names_the_mode_the_post_carried():
    """_copy_of goes by the mode the request carried, not power 0 or the command's own:
    a later command in the same request can have replaced it."""
    from custom_components.kumo_cloud.coordinator import _copy_of

    off = PendingCommand({"operationMode": "off"}, posted=True, posted_mode="off")
    assert _copy_of(off, {"operationMode": "off", "power": 0})
    assert not _copy_of(off, {"operationMode": "heat", "power": 0})
    replaced = PendingCommand({"operationMode": "cool"}, posted=True, posted_mode="off")
    assert not _copy_of(replaced, {"operationMode": "cool", "power": 1})
    auto = PendingCommand({"operationMode": "auto"}, posted=True, posted_mode="auto")
    assert _copy_of(auto, {"operationMode": "autoCool", "power": 1})
    assert not _copy_of(PendingCommand({"operationMode": "cool"}), {"operationMode": "cool"})

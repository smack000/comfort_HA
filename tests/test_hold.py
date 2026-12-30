"""heat_cool setpoints wait for the ones sent just before them (hold.py).

The coordinator tests run on a virtual clock against a small model of the cloud:
a command is written into the record at once with the old updatedAt, and the unit's
reports, scripted per test, replace the record with a new one. The sequences are
the live ones of 2026-12-21 (docs/evidence/2026-12-21, phase hold).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from custom_components.kumo_cloud import hold as hold_rule
from custom_components.kumo_cloud.api import (
    CommandSuperseded,
    KumoCloudConnectionError,
    KumoCloudRefusedError,
    KumoCloudUncertainError,
)
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import KumoCloudDevice
from custom_components.kumo_cloud.hold import CAPPED, CAPPED_OFF, DETECTOR, Hold

from .conftest import LIVING, detail

KEEP = ("spHeat", "spCool")
X = {"spHeat": 17, "spCool": 25}
Y = {"spHeat": 15.5, "spCool": 26.5}
Z = {"spHeat": 16, "spCool": 26}


# ---- the rule ----------------------------------------------------------------

EPOCH = 1_800_000_000.0


def new_hold(**overrides: Any) -> Hold:
    values = {
        "target": {"spHeat": 17.0, "spCool": 25.0},
        "sent": 100.0,
        "sent_cloud": EPOCH,
        "newest": datetime.fromtimestamp(EPOCH - 60, UTC),
    }
    return Hold(**{**values, **overrides})


def feed(
    hold: Hold, dated: float, heat: float = 17, cool: float = 25,
    read: float | None = None, **record: Any,
) -> str:
    """A GET whose report is dated `dated` seconds after the send."""
    raw = detail(**{"spHeat": heat, "spCool": cool, "realValues": {}, **record})
    return hold.feed(
        raw,
        datetime.fromtimestamp(EPOCH + dated, UTC),
        EPOCH + (dated if read is None else read),
    )


def test_a_late_report_on_target_releases_and_an_echo_does_not():
    hold = new_hold()
    assert feed(hold, 4) == "echo"
    assert hold.decide(105) is None
    assert feed(hold, 30) == "match"
    assert hold.decide(130) == DETECTOR


@pytest.mark.parametrize(("dated", "what"), [(15.0, "echo"), (15.5, "match")])
def test_the_line_between_echo_and_match(dated, what):
    assert feed(new_hold(), dated) == what


def test_silence_ends_at_the_cap():
    hold = new_hold()
    assert hold.decide(209.9) is None
    assert hold.decide(210) == CAPPED


def test_off_target_waits_for_the_later_cap():
    hold = new_hold()
    assert feed(hold, 20, 18, 24) == "off target"
    assert hold.decide(219.9) is None
    assert hold.decide(220) == CAPPED_OFF


def test_the_newest_report_counts():
    hold = new_hold()
    feed(hold, 20, 17, 24)
    assert feed(hold, 25) == "match"
    assert hold.decide(126) == DETECTOR
    assert feed(hold, 30, 17, 24) == "off target"
    assert hold.decide(131) is None


def test_other_values_under_an_old_stamp_are_ignored():
    hold = new_hold()
    assert feed(hold, -60) == "no news"
    feed(hold, 20)
    assert feed(hold, 20, 18, 24) == "no news"
    assert hold.matched


def test_the_first_record_is_the_baseline_when_none_was_known():
    hold = new_hold(newest=None)
    assert feed(hold, 30) == "baseline"
    assert not hold.matched
    assert feed(hold, 35) == "match"


@pytest.mark.parametrize(
    ("record", "what"),
    [
        ({"realValues": {"spCool": 24}}, "still pending"),
        ({"connected": False}, "unusable"),
        ({"power": 0}, "unusable"),
        ({"operationMode": "auto"}, "unusable"),
        ({"operationMode": "cool"}, "unusable"),
    ],
)
def test_records_that_confirm_nothing(record, what):
    hold = new_hold()
    assert feed(hold, 30, **record) == what
    assert hold.decide(135) is None


def test_an_unknown_clock_never_matches():
    hold = new_hold(sent_cloud=None)
    assert feed(hold, 30) == "no clock"
    assert hold.decide(140) is None
    assert hold.decide(210) == CAPPED


def test_a_stamp_ahead_of_the_read_does_not_hide_the_next_report():
    hold = new_hold()
    assert feed(hold, 60, read=30) == "ahead of the read"
    assert feed(hold, 35) == "match"


def test_a_first_record_from_the_future_is_not_the_baseline():
    hold = new_hold(newest=None)
    assert feed(hold, 600, read=30) == "ahead of the read"
    assert feed(hold, 35) == "baseline"
    assert feed(hold, 40) == "match"


def test_an_old_setpoint_does_not_stay_old_for_good():
    """Each may come back for STALE_FOR after the send that replaced it, however
    many sends follow."""
    first = new_hold(sent=0.0)
    first.add_stale({"spCool": 24})
    second = new_hold(sent=150.0, target={"spHeat": 17.0, "spCool": 26.0})
    second.follow(first)
    record = {"spHeat": 17, "spCool": 24, "operationMode": "autoCool", "power": 1}
    for now, shows in ((160, 26), (190, 24)):
        seen = dict(record)
        second.overlay(seen, set(), now)
        assert seen["spCool"] == shows
    third = new_hold(sent=320.0, target={"spHeat": 17.0, "spCool": 27.0})
    third.follow(second)
    assert [v for v, _ in third.stale["spCool"]] == [26.0]


def test_an_unknown_setpoint_never_matches():
    assert feed(new_hold(target={"spHeat": 17.0}), 30) == "off target"


# ---- the coordinator ---------------------------------------------------------


class Cloud:
    """The virtual clock, and the record the cloud would serve at each moment."""

    def __init__(self, coordinator, api) -> None:
        self.api = api
        self.loop = coordinator.hass.loop
        self.base, self.wall = self.loop.time(), time.time()
        self.t = 0.0  # Seconds since the start of the test.
        self.reports: list[tuple[float, dict[str, Any]]] = []
        self.posts: list[tuple[float, dict[str, Any]]] = []
        self.reads: list[float] = []
        self.read_error: Exception | None = None

    def report(self, at: float, heat: float, cool: float, mode: str = "autoCool", **more):
        self.reports.append(
            (at, {"spHeat": heat, "spCool": cool, "operationMode": mode, **more})
        )
        self.reports.sort(key=lambda r: r[0])

    async def get(self, serial: str, *, once: bool = False, timeout: float = 30):
        if self.t:
            self.reads.append(round(self.t, 1))
        if self.read_error is not None and self.t:
            raise self.read_error
        at, values = [r for r in self.reports if r[0] <= self.t][-1]
        record = detail(**{
            "updatedAt": datetime.fromtimestamp(self.wall + at, UTC).isoformat(),
            "realValues": {}, **values,
        })
        for sent_at, commands in self.posts:
            if sent_at > at:
                record.update(commands)
        return record

    async def post(self, serial: str, commands: dict[str, Any], still_wanted: Any):
        await asyncio.sleep(0)
        if not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        self.posts.append((round(self.t, 1), dict(commands)))
        self.api.sent.append((serial, dict(commands)))
        if self.api.send_results:
            result = self.api.send_results.pop(0)
            if isinstance(result, Exception):
                self.posts.pop()
                raise result
        return {}

    async def run(self, seconds: float) -> None:
        """Let time pass, a fifth of a second at a time."""
        for _ in range(round(seconds * 5)):
            self.t = round(self.t + 0.2, 1)
            for _ in range(12):
                await asyncio.sleep(0)

    async def send(self, device, commands, preserve=KEEP) -> asyncio.Task:
        """A call that may wait for its request; time is not moved for it."""
        keep = [key for key in preserve if key not in commands]
        task = asyncio.ensure_future(device.send_command(commands, keep))
        await self.run(0.4)
        return task


async def yes() -> bool:
    """For a stand-in that asked the request's own last look already."""
    return True


@pytest_asyncio.fixture
async def cloud(coordinator, api, monkeypatch):
    cloud = Cloud(coordinator, api)
    monkeypatch.setattr(cloud.loop, "time", lambda: cloud.base + cloud.t)
    coordinator._hold_clock = coordinator._guard_clock = lambda: cloud.t
    coordinator._wall_clock = lambda: cloud.wall + cloud.t
    monkeypatch.setattr(api, "get_device_details", cloud.get)
    monkeypatch.setattr(api, "send_command", cloud.post)
    yield cloud


async def start(coordinator, cloud, heat=18, cool=24, mode="autoCool") -> KumoCloudDevice:
    cloud.report(0, heat, cool, mode)
    coordinator.data = await coordinator._async_update_data()
    await cloud.run(1)
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


async def pair(coordinator, cloud, second=Y, **start_kwargs) -> tuple:
    """X at +1 s, then a second command 10 s later; returns its call's task."""
    device = await start(coordinator, cloud, **start_kwargs)
    first = await cloud.send(device, X)
    cloud.report(5, 17, 25)
    await cloud.run(9.6)
    assert first.done() and first.exception() is None
    return device, await cloud.send(device, second)


def shown(device) -> tuple:
    return device.device_data["spHeat"], device.device_data["spCool"]


async def test_a_different_second_command_waits_and_its_call_returns(coordinator, cloud):
    device, call = await pair(coordinator, cloud)
    assert call.done() and call.exception() is None
    assert [commands for _, commands in cloud.posts] == [X]
    assert shown(device) == (15.5, 26.5)
    await cloud.run(60)
    assert len(cloud.posts) == 1


async def test_it_goes_out_right_after_the_confirming_report(coordinator, cloud):
    await pair(coordinator, cloud)
    cloud.report(40, 17, 24)  # the late application, in two steps
    cloud.report(45, 17, 25)
    await cloud.run(60)
    assert [commands for _, commands in cloud.posts] == [X, Y]
    assert 45 < cloud.posts[1][0] <= 51


async def test_without_a_report_it_goes_out_at_the_cap(coordinator, cloud):
    await pair(coordinator, cloud)
    await cloud.run(130)
    assert len(cloud.posts) == 2
    assert 110 <= cloud.posts[1][0] - cloud.posts[0][0] <= 111


async def test_off_target_and_unresolved_it_goes_out_at_the_later_cap(coordinator, cloud):
    await pair(coordinator, cloud)
    cloud.report(50, 18, 24)
    await cloud.run(130)
    assert 120 <= cloud.posts[1][0] - cloud.posts[0][0] <= 121


async def test_reads_start_after_twenty_seconds_and_end_with_the_hold(coordinator, cloud):
    await pair(coordinator, cloud)
    cloud.reads.clear()
    await cloud.run(98)
    during = list(cloud.reads)
    await cloud.run(40)
    assert len(cloud.posts) == 2
    assert len(cloud.reads) - len(during) <= 2  # the last one, and the one after Y
    cloud.reads = during
    sent = cloud.posts[0][0]
    assert cloud.reads[0] - sent >= hold_rule.READ_FROM
    gaps = [b - a for a, b in zip(cloud.reads, cloud.reads[1:])]
    assert all(4.8 <= gap <= 5.6 for gap in gaps)
    assert len(cloud.reads) <= 21


async def test_no_reads_without_a_waiting_command(coordinator, cloud):
    device = await start(coordinator, cloud)
    await cloud.send(device, X)
    cloud.reads.clear()
    await cloud.run(100)
    assert len(cloud.reads) == 1  # the read after the send


async def test_the_newest_waiting_values_go_out_once(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    await cloud.send(device, Z)
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [X, Z]
    stale = coordinator._checks[LIVING].stale
    assert 15.5 not in stale["spHeat"]


async def test_back_to_the_values_sent_needs_no_wait(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    await cloud.send(device, X)
    await cloud.run(1)
    assert [commands for _, commands in cloud.posts] == [X, X]
    await cloud.run(150)
    assert len(cloud.posts) == 2


async def test_the_same_values_again_need_no_wait(coordinator, cloud):
    await pair(coordinator, cloud, second=X)
    await cloud.run(1)
    assert [commands for _, commands in cloud.posts] == [X, X]


async def test_after_the_cap_a_command_goes_out_at_once(coordinator, cloud):
    device = await start(coordinator, cloud)
    await cloud.send(device, X)
    await cloud.run(121)
    await cloud.send(device, Y)
    assert [commands for _, commands in cloud.posts] == [X, Y]


async def test_off_goes_out_at_once_with_the_waiting_setpoints(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    call = await cloud.send(device, {"operationMode": "off"}, preserve=())
    assert cloud.posts[1][1] == {**Y, "operationMode": "off"}
    assert LIVING not in coordinator._holds
    await cloud.run(150)
    assert call.done() and len(cloud.posts) == 2


async def test_cool_goes_out_at_once_and_its_setpoint_wins(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    await cloud.send(device, {"operationMode": "cool", "spCool": 23})
    assert cloud.posts[1][1] == {"spHeat": 15.5, "spCool": 23, "operationMode": "cool"}
    assert coordinator._checks[LIVING].mode == "cool"
    await cloud.run(150)
    assert len(cloud.posts) == 2


async def test_no_wait_in_cool(coordinator, cloud):
    device = await start(coordinator, cloud, mode="cool")
    await cloud.send(device, {"spCool": 25})
    await cloud.run(6)
    await cloud.send(device, {"spCool": 26})
    await cloud.run(1)
    assert [commands["spCool"] for _, commands in cloud.posts] == [25, 26]


async def test_the_return_to_auto_goes_at_once_and_the_next_setpoints_wait(coordinator, cloud):
    """The scheduler's pattern: the mode, then the setpoints seconds later."""
    device = await start(coordinator, cloud, 17, 25, mode="cool")
    await cloud.send(device, {"operationMode": "auto"})
    assert cloud.posts[0][1] == {"operationMode": "auto", **X}
    cloud.report(5, 17, 25)
    await cloud.run(6)
    await cloud.send(device, Y)
    await cloud.run(5)
    assert len(cloud.posts) == 1
    cloud.report(35, 17, 25)
    await cloud.run(35)
    assert cloud.posts[1][1] == Y


async def test_a_fan_command_goes_past_a_waiting_one_and_restarts_the_wait(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    await cloud.run(19)
    await cloud.send(device, {"fanSpeed": "low"}, preserve=())
    assert cloud.posts[1][1] == {"fanSpeed": "low"}
    fan_at = cloud.posts[1][0]
    cloud.reads.clear()
    await cloud.run(2)
    assert len(cloud.reads) == 1  # the read after a send, though setpoints wait
    cloud.report(fan_at + 3, 17, 25, fanSpeed="low")
    await cloud.run(18)
    assert len(cloud.posts) == 2  # dated too soon after the fan command
    # The fan command is cleared by a read though setpoints wait behind it.
    assert [c.commands for c in coordinator.pending[LIVING]] == [Y]
    cloud.report(fan_at + 25, 17, 25, fanSpeed="low")
    await cloud.run(15)
    assert cloud.posts[2][1] == Y


async def test_a_fan_command_alone_never_waits(coordinator, cloud):
    device = await start(coordinator, cloud)
    await cloud.send(device, X)
    await cloud.run(6)
    await cloud.send(device, {"fanSpeed": "low"}, preserve=())
    assert len(cloud.posts) == 2


async def test_a_fan_command_does_not_overtake_one_for_the_same_key(coordinator, cloud):
    device, _ = await pair(coordinator, cloud, second={**Y, "fanSpeed": "high"})
    await cloud.send(device, {"fanSpeed": "low"}, preserve=())
    assert len(cloud.posts) == 1
    await cloud.run(130)
    assert cloud.posts[1][1] == {**Y, "fanSpeed": "low"}


async def test_a_kept_setpoint_is_not_a_late_reports(coordinator, cloud):
    """Back from cool with 17/25; heat to 16 waits; a late report shows the old
    heat_cool 24.5: the request keeps 25, which nobody changed."""
    device = await start(coordinator, cloud, 17.5, 24.5)
    await cloud.send(device, {"operationMode": "cool", **X})
    cloud.report(4, 17, 25, mode="cool")
    await cloud.run(20)
    await cloud.send(device, {"operationMode": "auto"})
    cloud.report(24, 17, 25)
    await cloud.run(8)
    await cloud.send(device, {"spHeat": 16})
    cloud.report(50, 17, 24.5)
    await cloud.run(130)
    assert cloud.posts[-1][1] == {"spHeat": 16, "spCool": 25}


async def test_a_kept_setpoint_changed_in_the_app_stays(coordinator, cloud):
    device, _ = await pair(coordinator, cloud, second={"spHeat": 16})
    cloud.report(30, 17, 27)
    await cloud.run(20)
    # Back to 17 heat is not back to what was sent: the app changed the other one.
    await cloud.send(device, {"spHeat": 17})
    assert len(cloud.posts) == 1
    await cloud.run(130)
    assert cloud.posts[1][1] == {"spHeat": 17, "spCool": 27}


async def test_a_release_goes_by_the_command_sent_last(coordinator, cloud):
    """Y goes out on X's report; Z waits for Y's, not for X's."""
    device, _ = await pair(coordinator, cloud)
    cloud.report(40, 17, 25)
    await cloud.run(35)
    assert len(cloud.posts) == 2
    sent = cloud.posts[1][0]
    await cloud.run(4)
    await cloud.send(device, Z)
    cloud.report(sent + 6, 15.5, 26.5)
    await cloud.run(40)
    assert len(cloud.posts) == 2
    cloud.report(sent + 50, 15.5, 26.5)
    await cloud.run(20)
    assert cloud.posts[2][1] == Z


async def test_the_settle_check_waits_for_the_released_command(coordinator, cloud):
    await pair(coordinator, cloud)
    await cloud.run(110)
    released = cloud.posts[1][0]
    cloud.report(released + 3, 15.5, 26.5)
    cloud.report(released + 60, 17, 25)  # lost all the same
    await cloud.run(160)
    assert len(cloud.posts) == 2
    await cloud.run(30)
    assert cloud.posts[2][1] == Y
    assert cloud.posts[2][0] - released >= 180


async def test_a_failed_read_leaves_it_to_the_cap(coordinator, cloud):
    await pair(coordinator, cloud)
    cloud.reads.clear()
    cloud.read_error = KumoCloudConnectionError("Request timeout")
    cloud.report(40, 17, 25)
    await cloud.run(130)
    in_hold = [t for t in cloud.reads if t < cloud.posts[1][0]]
    assert len(in_hold) == 1
    assert 110 <= cloud.posts[1][0] - cloud.posts[0][0] <= 111


async def test_an_unknown_cloud_clock_leaves_it_to_the_cap(coordinator, cloud, api):
    api.clock_offset = None
    await pair(coordinator, cloud)
    cloud.report(40, 17, 25)
    await cloud.run(130)
    assert 110 <= cloud.posts[1][0] - cloud.posts[0][0] <= 111


async def test_a_refused_held_command_is_logged_and_dropped(coordinator, cloud, api, caplog):
    device, call = await pair(coordinator, cloud)
    assert call.exception() is None
    api.send_results = [KumoCloudConnectionError("HTTP error: 400")]
    with caplog.at_level(logging.WARNING):
        await cloud.run(130)
    assert "was not sent: HTTP error: 400" in caplog.text
    assert shown(device) == (17, 25)
    assert LIVING not in coordinator._hold_tasks
    assert coordinator._guards[LIVING].known["spHeat"] == 17


async def test_a_cut_off_command_is_waited_for_too(coordinator, cloud, api):
    device = await start(coordinator, cloud)
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    call = await cloud.send(device, X)
    assert isinstance(call.exception(), Exception)
    await cloud.run(8)
    await cloud.send(device, Y)
    assert cloud.posts == []  # X failed in the model's record, and Y waits
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [Y]


async def test_shutdown_during_a_hold_sends_nothing(coordinator, cloud, caplog):
    await pair(coordinator, cloud)
    with caplog.at_level(logging.WARNING):
        await coordinator.async_shutdown()
        await cloud.run(130)
    assert len(cloud.posts) == 1
    assert "shutting down" in caplog.text


async def test_a_unit_that_left_the_account_during_a_hold(coordinator, cloud, api, caplog):
    await pair(coordinator, cloud)
    api.zones = []
    with caplog.at_level(logging.WARNING):
        await coordinator._async_update_data()
        await cloud.run(130)
    assert len(cloud.posts) == 1
    assert "the unit left the account" in caplog.text
    assert LIVING not in coordinator._holds and LIVING not in coordinator._hold_tasks


async def test_a_hold_that_breaks_does_not_leave_its_command_waiting(
    coordinator, cloud, monkeypatch, caplog
):
    device, _ = await pair(coordinator, cloud)

    async def broken(*args: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(coordinator, "_hold_read", broken)
    await cloud.run(30)
    assert LIVING not in coordinator._hold_tasks
    assert not coordinator._held(LIVING)
    assert "was not sent: boom" in caplog.text


async def test_a_slow_read_after_a_send_does_not_keep_off_waiting(
    coordinator, cloud, api, monkeypatch
):
    device = await start(coordinator, cloud)
    gate = asyncio.Event()

    async def stalled(serial, **kwargs):
        await gate.wait()
        return await cloud.get(serial)

    monkeypatch.setattr(api, "get_device_details", stalled)
    await cloud.send(device, X)
    await cloud.run(2)
    await cloud.send(device, {"operationMode": "off"}, preserve=())
    await cloud.run(5)
    assert [c.get("operationMode") for _, c in cloud.posts] == [None, "off"]
    gate.set()
    await cloud.run(1)


async def test_diagnostics_describe_the_hold(coordinator, cloud):
    await pair(coordinator, cloud)
    described = coordinator.describe_hold(LIVING)
    assert described["target"] == {"spHeat": 17.0, "spCool": 25.0}
    assert described["waiting"] == [Y]
    assert coordinator.describe_hold("other") is None


async def test_a_reconnect_in_another_mode_during_a_hold(coordinator, cloud):
    """The unit comes back in heat: it is put back at once, with what waited."""
    await pair(coordinator, cloud)
    cloud.report(22, 17, 25, connected=False)
    cloud.report(40, 17, 25, mode="heat")
    await cloud.run(45)
    assert [commands for _, commands in cloud.posts] == [X, {"operationMode": "auto", **Y}]
    cloud.report(60, 15.5, 26.5)
    await cloud.run(150)
    assert len(cloud.posts) == 2


async def test_a_newer_push_keeps_an_older_read_from_releasing(coordinator, cloud, api, monkeypatch):
    """The read matched; while its answer was on its way a push said otherwise."""
    device, _ = await pair(coordinator, cloud)
    cloud.report(30, 17, 25)

    async def overtaken(serial, **kwargs):
        record = await cloud.get(serial)
        if record["updatedAt"] == cloud_stamp(cloud, 30):
            coordinator.apply_push_update(
                LIVING, {"spCool": 24, "updatedAt": cloud_stamp(cloud, 31)}
            )
        return record

    monkeypatch.setattr(api, "get_device_details", overtaken)
    await cloud.run(40)
    assert len(cloud.posts) == 1


def cloud_stamp(cloud, at: float) -> str:
    return datetime.fromtimestamp(cloud.wall + at, UTC).isoformat()


async def test_a_read_stuck_on_the_token_does_not_move_the_cap(
    coordinator, cloud, api, monkeypatch
):
    await pair(coordinator, cloud)
    gate = asyncio.Event()

    async def stuck(serial, **kwargs):
        await gate.wait()
        return await cloud.get(serial)

    monkeypatch.setattr(api, "get_device_details", stuck)
    await cloud.run(130)
    assert 110 <= cloud.posts[1][0] - cloud.posts[0][0] <= 111
    gate.set()
    await cloud.run(2)


async def test_a_run_of_fan_commands_does_not_hold_setpoints_for_good(coordinator, cloud):
    device, _ = await pair(coordinator, cloud)
    for speed in ("low", "quiet", "low", "quiet", "low", "quiet"):
        await cloud.send(device, {"fanSpeed": speed}, preserve=())
        await cloud.run(40)
    sent = [at for at, commands in cloud.posts if "spHeat" in commands]
    assert len(sent) == 2 and sent[1] - sent[0] < 130


async def test_what_waits_is_not_overtaken_by_what_is_newer(coordinator, cloud):
    device, _ = await pair(coordinator, cloud, second={**Y, "fanSpeed": "high"})
    await cloud.send(device, {"fanSpeed": "low", "airDirection": "swing"}, preserve=())
    await cloud.send(device, {"airDirection": "vertical"}, preserve=())
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [
        X, {**Y, "fanSpeed": "low", "airDirection": "vertical"}
    ]


async def test_a_unit_that_left_with_its_request_out_leaves_nothing(
    coordinator, cloud, api, monkeypatch
):
    device = await start(coordinator, cloud)
    gate = asyncio.Event()

    async def slow(serial, commands, still_wanted=None):
        await gate.wait()
        return {}

    monkeypatch.setattr(api, "send_command", slow)
    await cloud.send(device, {"operationMode": "auto", **Y})
    api.zones = []
    await coordinator._async_update_data()
    gate.set()
    await cloud.run(3)
    assert not coordinator._holds and not coordinator._checks and not coordinator._other_mode


async def test_the_clouds_clock_is_not_ours(coordinator, cloud, api, monkeypatch):
    """Stamps an hour ahead of Home Assistant's clock; the wait is the same."""
    monkeypatch.setattr(cloud, "wall", cloud.wall + 3600)
    coordinator._wall_clock = lambda: cloud.wall - 3600 + cloud.t
    api.clock_offset = 3600.0
    await pair(coordinator, cloud)
    cloud.report(12, 17, 25)  # an echo, 11 s after the send
    cloud.report(40, 17, 25)
    await cloud.run(60)
    assert 40 < cloud.posts[1][0] <= 46


@pytest.mark.parametrize("second", [Y, {**Y, "operationMode": "auto"}])
async def test_a_mode_set_in_the_app_ends_the_wait(coordinator, cloud, caplog, second):
    """Cool at 23 chosen in the app meanwhile: the range that waited stays out, also one
    that names heat_cool."""
    device, _ = await pair(coordinator, cloud, second)
    cloud.report(30, 17, 23, mode="cool")
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [X]
    assert "no longer in heat_cool" in caplog.text
    assert shown(device) == (17, 23)


@pytest.mark.parametrize("confirmed", [False, True])
async def test_an_off_in_the_app_ends_the_wait_of_a_range_that_names_the_mode(
    coordinator, cloud, confirmed
):
    """Also while the command before it still counts as on its way."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.run(130)
    named = {"operationMode": "auto"}
    if not confirmed:
        cloud.read_error = KumoCloudConnectionError("failed")
    await cloud.send(device, {**named, **X})
    if confirmed:
        cloud.report(cloud.t + 1, X["spHeat"], X["spCool"])
    await cloud.run(6)
    await cloud.send(device, {**named, **Y})
    await cloud.run(5)
    cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
    cloud.read_error = None
    await cloud.run(300)  # Shown until then if no read ever showed the first command.
    assert [commands for _, commands in cloud.posts] == [{**named, **X}]
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["power"] == 0


async def test_a_second_turn_on_goes_out_if_the_unit_never_took_the_first(
    coordinator, cloud
):
    """The unit only ever said off, from before the second one: nobody chose that since."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.send(device, {"operationMode": "off"}, ())
    cloud.report(3, 17, 24.5, mode="off", power=0)
    await cloud.run(20)
    await cloud.send(device, {"operationMode": "auto"})
    cloud.report(cloud.t + 5, 17, 24.5, mode="off", power=0)
    await cloud.run(6)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(4)
    await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(40)
    assert [c["operationMode"] for _, c in cloud.posts] == ["off", "auto", "auto"]


async def test_a_turn_on_asked_for_after_an_off_in_the_app_goes_out(coordinator, cloud):
    """The off is seen only while the turn-on waits, but it is the older one."""
    device, _ = await pair(coordinator, cloud)
    cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
    await cloud.run(3)
    await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(130)
    assert cloud.posts[-1][1] == {"operationMode": "auto", **Y}


async def test_a_read_that_cannot_be_used_does_not_drop_what_waits(
    coordinator, cloud, monkeypatch
):
    await pair(coordinator, cloud)

    def broken(*args: Any) -> None:
        raise ValueError("bad record")

    with monkeypatch.context() as patch:
        patch.setattr(coordinator, "_take_read", broken)
        await cloud.run(30)
    await cloud.run(100)
    assert [commands for _, commands in cloud.posts] == [X, Y]


async def test_setpoints_wait_after_a_cut_off_return_to_auto(coordinator, cloud, api):
    device = await start(coordinator, cloud, 17, 25, mode="cool")
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(6)
    await cloud.send(device, Y)
    await cloud.run(5)
    assert cloud.posts == []
    await cloud.run(120)
    assert [commands for _, commands in cloud.posts] == [Y]


async def test_a_fan_command_does_not_take_what_waits_into_cool(coordinator, cloud):
    """Cool is set in the app; a fan command goes out before the wait's next look."""
    device, _ = await pair(coordinator, cloud)
    coordinator.apply_push_update(
        LIVING, {"operationMode": "cool", "spCool": 23, "updatedAt": cloud_stamp(cloud, cloud.t)}
    )
    cloud.report(cloud.t, 17, 23, mode="cool")
    await cloud.send(device, {"fanSpeed": "low"}, preserve=())
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [X, {"fanSpeed": "low"}]


async def test_a_setpoint_seen_again_may_come_back_for_the_whole_time(coordinator, cloud):
    device = await start(coordinator, cloud)
    await cloud.send(device, X)
    cloud.report(5, 17, 25)
    await cloud.run(140)
    cloud.report(141, 18, 24)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(1)
    await cloud.send(device, Y)
    sent = cloud.posts[1][0]
    until = dict(coordinator._holds[LIVING].stale["spCool"])
    assert until[24.0] == pytest.approx(sent + hold_rule.STALE_FOR, abs=0.5)
    assert until[25.0] < sent + 60


async def turned_on(coordinator, cloud) -> KumoCloudDevice:
    """Austin 2026-12-22: heat_cool 10 s after an off."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.send(device, {"operationMode": "off"}, ())
    cloud.report(3, 17, 24.5, mode="off", power=0)
    await cloud.run(9.6)
    await cloud.send(device, {"operationMode": "auto"})
    return device


async def test_a_range_waiting_while_the_unit_falls_back_to_cool_is_sent(
    coordinator, cloud, caplog
):
    """The unit left heat_cool by itself: nobody chose cool over the range."""
    device = await turned_on(coordinator, cloud)
    cloud.report(cloud.t + 1, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    call = await cloud.send(device, X)
    assert call.done() and call.exception() is None
    cloud.report(cloud.t + 3, 17, 24.5, mode="cool")
    for _ in range(28):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        assert (device.device_data["operationMode"], *shown(device)) == ("auto", 17, 25)
    assert cloud.posts[-1][1] == {"operationMode": "auto", **X}
    assert "was not sent" not in caplog.text


async def test_an_off_that_was_refused_stops_the_repair_of_a_turn_on(
    coordinator, cloud, api
):
    """The cloud dropped the turn-on; the off after it fails. The unit is off, as last
    asked for: nothing turns it on."""
    device = await turned_on(coordinator, cloud)
    await cloud.run(3)
    check = coordinator._checks[LIVING]
    took = f"{datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat()}"
    copy = {**coordinator.devices[LIVING], "updatedAt": took, "power": 0}
    check.watch_copy({
        **copy, "operationMode": "auto", "realValues": {"operationMode": "off"},
    }, datetime.fromisoformat(took), datetime.now(UTC))
    cloud.report(cloud.t, 17, 24.5, mode="off", power=0, updatedAt=took)
    await coordinator.async_refresh_device(LIVING)
    assert check.took is not None and device.device_data["operationMode"] == "auto"
    api.send_results = [KumoCloudConnectionError("Connection error")]
    call = await cloud.send(device, {"operationMode": "off"}, ())
    await cloud.run(6)
    assert isinstance(call.exception(), KumoCloudConnectionError)
    assert device.device_data["power"] == 0
    posts = len(cloud.posts)
    await cloud.run(400)
    assert len(cloud.posts) == posts


@pytest.mark.parametrize("real", [{"operationMode": "cool", "power": 1}, {}])
async def test_an_off_the_cloud_dropped_is_sent_again(
    coordinator, cloud, real
):
    """The cloud kept the turn-on of 2026-12-22 for 150 s, then took it back."""
    device = await start(coordinator, cloud, 18, 24, mode="cool")
    copied = datetime.fromtimestamp(cloud.wall + 1.1, UTC).isoformat()
    cloud.report(
        1.1, 18, 24, mode="off", power=0, updatedAt=copied,
        realValues=real,
    )
    cloud.report(151, 18, 24, mode="cool", updatedAt=copied)
    await cloud.send(device, {"operationMode": "off"}, ())
    for _ in range(32):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        assert device.device_data["power"] == 0
    await cloud.run(5)
    assert [commands for _, commands in cloud.posts] == [{"operationMode": "off"}] * 2
    assert 160 <= cloud.posts[1][0] - cloud.posts[0][0] <= 164


async def test_a_waiting_range_keeps_its_time_when_the_unit_falls_back(
    coordinator, cloud
):
    """Cool by itself 10 s after the turn-on: no reason to send two ranges so close."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await cloud.send(device, X)
    cloud.report(sent + 10, 17, 24.5, mode="cool")
    for _ in range(26):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    assert [commands for at, commands in cloud.posts if at > sent] == [
        {"operationMode": "auto", **X}
    ]
    assert cloud.posts[-1][0] - sent >= 100


async def test_a_fan_command_does_not_release_a_range_after_a_fall_back(
    coordinator, cloud
):
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)  # Heat_cool is confirmed.
    await cloud.send(device, X)
    cloud.report(sent + 10, 17, 24.5, mode="cool")
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    await cloud.send(device, {"fanSpeed": "low"}, ())
    await cloud.run(3)
    assert [commands for at, commands in cloud.posts if at > sent] == [{"fanSpeed": "low"}]
    assert shown(device) == (17, 25)


async def fell_back(coordinator, cloud):
    """Turned on, in heat_cool for a moment, then in cool by itself."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 10, 17, 24.5, mode="cool")
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    return entity, sent


async def set_range(cloud, entity) -> asyncio.Task:
    task = asyncio.ensure_future(
        entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
    )
    await cloud.run(3)
    return task


@pytest.mark.parametrize(("off_at", "call_after"), [(125, 120), (40, 35)])
async def test_a_range_never_turns_on_a_unit_whose_off_was_not_seen_yet(
    coordinator, cloud, off_at, call_after
):
    """Turned off in the app after it fell back to cool by itself."""
    entity, sent = await fell_back(coordinator, cloud)
    posts = len(cloud.posts)
    cloud.report(sent + off_at, 17, 24.5, mode="off", power=0)
    await cloud.run(call_after)
    assert entity.hvac_mode == "heat_cool"
    call = await set_range(cloud, entity)
    if off_at > 120:
        assert "meant for heat_cool" in str(call.exception())
    await cloud.run(200)
    await coordinator.async_refresh_device(LIVING)
    assert len(cloud.posts) == posts and entity.hvac_mode == "off"


async def test_a_mode_on_its_way_from_the_app_is_not_a_fall_back(coordinator, cloud):
    """Cool on the same setpoints, after the unit fell back to heat by itself."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 10, 17, 24.5, mode="heat")
    await cloud.run(20)
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["operationMode"] == "auto"
    before = datetime.fromtimestamp(cloud.wall + sent + 10, UTC).isoformat()
    cloud.report(
        sent + 24, 17, 24.5, mode="cool", realValues={"operationMode": "heat"},
        updatedAt=before,
    )
    await cloud.run(4)
    posts = len(cloud.posts)
    call = await cloud.send(device, {"spHeat": 17, "spCool": 24.5})
    await cloud.run(3)
    assert "meant for heat_cool" in str(call.exception())
    assert device.device_data["operationMode"] == "cool"
    cloud.report(sent + 40, 17, 24.5, mode="cool")
    for _ in range(60):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        assert device.device_data["operationMode"] == "cool"
    assert len(cloud.posts) == posts


async def test_an_older_mode_still_in_a_read_is_not_a_newer_command(coordinator, cloud):
    """That read was out when heat_cool was sent."""
    await turned_on(coordinator, cloud)
    check = coordinator._checks[LIVING]
    copy = detail(operationMode="cool", realValues={"operationMode": "off"})
    now = datetime.now(UTC)
    assert not check.watch_copy(copy, now, check.reads_from)
    assert check.watch_copy(copy, now, now)


@pytest.mark.parametrize("where", ["app", "Home Assistant"])
async def test_the_mode_shown_is_not_sent_ahead_of_a_newer_off(
    coordinator, cloud, monkeypatch, api, where
):
    """Dry from the app shows late. The same setpoints again would send heat_cool."""
    device = await start(coordinator, cloud, 17, 24.5, mode="cool")
    await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(2)
    cloud.report(cloud.t, 17, 22, mode="dry")
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["operationMode"] == "auto"
    posts = len(cloud.posts)
    gate = asyncio.Event()

    async def waits(serial, commands, still_wanted=None):
        await gate.wait()
        if still_wanted is not None and not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        return await cloud.post(serial, commands, yes)

    monkeypatch.setattr(api, "send_command", waits)
    call = await cloud.send(device, {"spHeat": 17, "spCool": 24.5})
    await cloud.run(6)
    if where == "app":
        coordinator.apply_push_update(LIVING, {
            "operationMode": "off", "power": 0,
            "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
        })
    else:
        await cloud.send(device, {"operationMode": "off"}, ())
    gate.set()
    await cloud.run(8)
    assert "meant for heat_cool" in str(call.exception())
    assert [c for _, c in cloud.posts[posts:]] == (
        [] if where == "app" else [{"operationMode": "off"}]
    )


@pytest.mark.parametrize("off_seen", ["before the call", "while it waits"])
async def test_the_mode_shown_is_not_sent_to_a_unit_turned_off(
    coordinator, cloud, off_seen
):
    """Dry, then off, from the app within the 30 s in which our heat_cool still shows."""
    device = await start(coordinator, cloud, 17, 24.5, mode="cool")
    await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(2)
    cloud.report(cloud.t, 17, 22, mode="dry")
    if off_seen == "before the call":
        cloud.report(cloud.t + 0.2, 17, 22, mode="off", power=0)
        await cloud.run(1)
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["operationMode"] == "auto"
    call = await cloud.send(device, {"spHeat": 17, "spCool": 24.5})
    if off_seen != "before the call":
        cloud.report(cloud.t, 17, 22, mode="off", power=0)
        await coordinator.async_refresh_device(LIVING)
    await cloud.run(8)
    assert call.done()
    assert [c for _, c in cloud.posts[1:]] == [{"spHeat": 17, "spCool": 24.5}]


async def test_a_range_does_not_change_the_setpoint_of_a_newer_mode(coordinator, cloud):
    """Cool in the app is seen while the range waits for the gap between requests."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.run(130)
    await cloud.send(device, {"fanSpeed": "low"}, ())
    call = await cloud.send(device, {"spHeat": 16, "spCool": 26})
    cloud.report(cloud.t, 17, 22, mode="cool")
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(8)
    assert "meant for heat_cool" in str(call.exception())
    assert [c for _, c in cloud.posts] == [{"fanSpeed": "low"}]


async def test_a_read_that_a_newer_push_beat_does_not_end_the_watch(
    coordinator, cloud, monkeypatch, api
):
    """It shows cool on its way; the unit has reported heat_cool since."""
    await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    before = datetime.fromtimestamp(cloud.wall + sent + 3, UTC).isoformat()
    cloud.report(
        cloud.t, 17, 24.5, mode="cool", realValues={"operationMode": "auto"},
        updatedAt=before,
    )

    async def overtaken(*args, **kwargs):
        record = await cloud.get(*args, **kwargs)
        coordinator.apply_push_update(LIVING, {
            "operationMode": "autoHeat", "power": 1,
            "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
        })
        return record

    monkeypatch.setattr(api, "get_device_details", overtaken)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator._checks[LIVING].back


async def test_a_range_asked_for_during_a_failed_read_does_not_go_with_the_mode(
    coordinator, cloud, monkeypatch, api
):
    """A fan call owns the request. The first range is refused, the second needs its own
    look at the unit, which someone turned off."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 10, 17, 24.5, mode="cool")
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(110)
    posts = len(cloud.posts)
    gate, tries = asyncio.Event(), []

    async def first_fails(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            await gate.wait()
            raise KumoCloudConnectionError("failed")
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", first_fails)
    # A lock held for a moment, so that both calls are in the first one's batch.
    async with coordinator._send_locks[LIVING]:
        fan = asyncio.ensure_future(device.send_command({"fanSpeed": "low"}))
        await cloud.run(0.4)
        first = asyncio.ensure_future(device.send_command({"spHeat": 17, "spCool": 24.5}))
        await cloud.run(0.4)
    await cloud.run(3)
    second = asyncio.ensure_future(device.send_command({"spHeat": 17, "spCool": 24.5}))
    await cloud.run(1)
    cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
    gate.set()
    await cloud.run(20)
    assert fan.exception() is None
    assert "could not be read" in str(first.exception())
    assert "meant for heat_cool" in str(second.exception())
    assert [c for _, c in cloud.posts[posts:]] == [{"fanSpeed": "low"}]


async def test_a_range_asked_for_during_a_read_does_not_take_a_fan_call_with_it(
    coordinator, cloud, monkeypatch, api
):
    """The read finds dry, chosen in the app: the fan call goes all the same, alone."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    cloud.report(sent + 10, 17, 24.5, mode="cool")
    for _ in range(3):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    await cloud.run(110)
    posts, gate = len(cloud.posts), asyncio.Event()

    async def waits(*args, **kwargs):
        await gate.wait()
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", waits)
    async with coordinator._send_locks[LIVING]:
        fan = asyncio.ensure_future(device.send_command({"fanSpeed": "low"}))
        await cloud.run(0.4)
        first = asyncio.ensure_future(device.send_command({"spHeat": 17, "spCool": 24.5}))
        await cloud.run(0.4)
    await cloud.run(1)
    asyncio.ensure_future(device.send_command({"spHeat": 17, "spCool": 24.5}))
    await cloud.run(1)
    cloud.report(cloud.t, 17, 22, mode="dry")
    gate.set()
    await cloud.run(20)
    assert fan.exception() is None
    assert "meant for heat_cool" in str(first.exception())
    assert cloud.posts[posts][1] == {"fanSpeed": "low"}


async def test_a_range_skipped_for_its_own_read_does_not_go_after_a_newer_one(
    coordinator, cloud, monkeypatch, api
):
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts, gate, device = len(cloud.posts), asyncio.Event(), entity.device

    async def waits(*args, **kwargs):
        await gate.wait()
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", waits)
    calls = []
    for commands in (X, Y, {**Z, "operationMode": "auto"}):
        calls.append(asyncio.ensure_future(device.send_command(commands)))
        await cloud.run(0.4)
    gate.set()
    await cloud.run(150)
    assert calls[-1].exception() is None
    sent = [c for _, c in cloud.posts[posts:]]
    assert {**sent[-1], "operationMode": "auto"} == {**Z, "operationMode": "auto"}
    assert shown(device) == (16, 26)


async def test_an_off_behind_a_range_that_came_during_a_read_goes_at_once(
    coordinator, cloud, monkeypatch, api
):
    """The read finds the unit back in heat_cool."""
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts, gate, device = len(cloud.posts), asyncio.Event(), entity.device

    async def waits(*args, **kwargs):
        await gate.wait()
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", waits)
    calls = []
    for commands in (X, Y, {"operationMode": "off"}):
        calls.append(asyncio.ensure_future(device.send_command(commands)))
        await cloud.run(0.4)
    cloud.report(cloud.t, 17, 24.5)
    gate.set()
    await cloud.run(2)
    assert [c for _, c in cloud.posts[posts:]] == [{**Y, "operationMode": "off"}]
    await cloud.run(2)
    assert all(call.exception() is None for call in calls)


async def test_a_range_goes_out_if_one_more_read_shows_heat_cool_again(coordinator, cloud):
    """Cool from the app while it waited for its turn, and heat_cool there after it."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.run(130)
    await cloud.send(device, {"fanSpeed": "low"}, ())
    await cloud.run(2)
    call = await cloud.send(device, X)
    coordinator.apply_push_update(LIVING, {
        "operationMode": "cool", "power": 1,
        "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
    })
    cloud.report(cloud.t + 1, 17, 24.5)
    await cloud.run(8)
    assert call.exception() is None
    assert [c for _, c in cloud.posts[1:]] == [X]


async def test_a_range_alone_is_stopped_by_a_newer_mode_too(
    coordinator, cloud, monkeypatch, api
):
    """In heat_cool as it was asked for. Cool from the app comes while the request waits."""
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.run(130)
    gate = asyncio.Event()

    async def waits(serial, commands, still_wanted=None):
        await gate.wait()
        if still_wanted is not None and not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        return await cloud.post(serial, commands, yes)

    monkeypatch.setattr(api, "send_command", waits)
    call = await cloud.send(device, {"spHeat": 16, "spCool": 26})
    coordinator.apply_push_update(LIVING, {
        "operationMode": "cool", "power": 1, "spCool": 22,
        "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
    })
    gate.set()
    await cloud.run(4)
    assert "meant for heat_cool" in str(call.exception()) and not cloud.posts


def gated(cloud, monkeypatch, api) -> asyncio.Event:
    """Requests wait, as for the rate limit or a new token, until the event is set."""
    gate = asyncio.Event()

    async def waits(serial, commands, still_wanted=None):
        await gate.wait()
        return await cloud.post(serial, commands, still_wanted)

    monkeypatch.setattr(api, "send_command", waits)
    return gate


@pytest.mark.parametrize(
    "then",
    [
        "stays", "stays, close behind the last range", "off in the app", "off not seen yet",
        "cool on its way from the app", "not read", "the unit left the account", "off from Home Assistant",
    ],
)
async def test_a_range_takes_heat_cool_along_if_the_unit_falls_out_while_it_waits(
    coordinator, cloud, monkeypatch, api, then
):
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 20, 17, 24.5)
    await cloud.run(112)
    await coordinator.async_refresh_device(LIVING)
    posts, gate = len(cloud.posts), gated(cloud, monkeypatch, api)
    call = await cloud.send(device, X)
    cloud.report(cloud.t, 17, 24.5, mode="cool")
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.fell_out(LIVING)
    if then == "stays, close behind the last range":  # Late reports still come then.
        coordinator._holds[LIVING].sent = cloud.t
    if then == "off from Home Assistant":
        await cloud.send(device, {"operationMode": "off"}, ())
    elif then == "off not seen yet":
        await cloud.run(1)
        cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
    elif then == "cool on its way from the app":  # On the same setpoints.
        copy = datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat()
        await cloud.run(1)
        cloud.report(
            cloud.t, 17, 24.5, mode="cool", updatedAt=copy,
            realValues={"operationMode": "autoCool"},
        )
    elif then == "not read":
        cloud.read_error = KumoCloudConnectionError("failed")
    elif then == "the unit left the account":
        monkeypatch.setattr(coordinator, "_zone_has", lambda serial: False)
    elif not then.startswith("stays"):
        await cloud.run(1)
        coordinator.apply_push_update(LIVING, {
            "operationMode": "off", "power": 0,
            "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
        })
    gate.set()
    await cloud.run(3)
    repeated = {**X, "operationMode": "auto"}
    out = {"off from Home Assistant": [{"operationMode": "off"}]}
    assert [c for _, c in cloud.posts[posts:]] == (
        [repeated] if then.startswith("stays") else out.get(then, [])
    )
    why = "could not be read" if then == "not read" else "meant for heat_cool"
    assert then.startswith("stays") or why in str(call.exception())
    if then == "stays":  # Checked like any other return to heat_cool.
        cloud.report(cloud.t + 40, 17, 25, mode="cool")
        for _ in range(4):
            await cloud.run(50)
            await coordinator.async_refresh_device(LIVING)
        assert [c for _, c in cloud.posts[posts + 1:]] == [repeated]


async def test_an_off_no_read_showed_before_a_waiting_range_went_out_stays(
    coordinator, cloud, monkeypatch, api
):
    """Austin 2026-12-26, twice, as recorded. A report from before the off covered it. The
    unit did turn off; the cloud kept heat_cool for 150 s and took it back."""
    device = await turned_on(coordinator, cloud)
    cloud.report(cloud.posts[-1][0] + 20, 17, 24.5)
    await cloud.run(112)
    posts, gate = len(cloud.posts), gated(cloud, monkeypatch, api)
    await cloud.send(device, X)
    cloud.report(cloud.t, 17, 24.5, mode="cool")
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.fell_out(LIVING)
    gate.set()
    await cloud.run(1)
    at = cloud.t + 1
    stamp = datetime.fromtimestamp(cloud.wall + at, UTC).isoformat()
    heat, cool = X["spHeat"], X["spCool"]
    cloud.report(at, heat, cool, mode="auto", power=0, realValues={"operationMode": "off"})
    cloud.report(at + 153, heat, cool, mode="off", power=0, updatedAt=stamp)
    modes = []
    for _ in range(60):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        shown = device.device_data
        modes.append("off" if shown["power"] == 0 else shown["operationMode"])
    assert [c for _, c in cloud.posts[posts:]] == [{**X, "operationMode": "auto"}]
    # The off shows once the time for late reports is over, and nothing hides it again.
    assert modes == ["auto"] * 5 + ["off"] * 55


@pytest.mark.parametrize("left", [False, True])
async def test_a_fan_call_goes_out_if_the_range_with_it_is_no_longer_wanted(
    coordinator, cloud, monkeypatch, api, left
):
    device = await start(coordinator, cloud, 17, 24.5)
    await cloud.run(130)
    gate = gated(cloud, monkeypatch, api)
    async with coordinator._send_locks.setdefault(LIVING, asyncio.Lock()):
        calls = [
            asyncio.ensure_future(device.send_command(commands))
            for commands in ({"fanSpeed": "low"}, X)
        ]
        await cloud.run(0.4)
    await cloud.run(0.4)
    coordinator.apply_push_update(LIVING, {
        "operationMode": "cool", "power": 1, "spCool": 22,
        "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
    })
    if left:
        monkeypatch.setattr(coordinator, "_zone_has", lambda serial: False)
    gate.set()
    await cloud.run(4)
    assert "meant for heat_cool" in str(calls[1].exception())
    if left:  # Nothing goes to a unit that left the account.
        assert calls[0].exception() is not None and not cloud.posts
        return
    assert calls[0].exception() is None
    assert [c for _, c in cloud.posts] == [{"fanSpeed": "low"}]
    assert not any(c.state != "sent" for c in coordinator.pending.get(LIVING, []))


async def test_a_fan_call_with_a_range_that_waits_needs_no_read(coordinator, cloud):
    entity, sent = await fell_back(coordinator, cloud)
    cloud.read_error = KumoCloudConnectionError("failed")
    fan = asyncio.ensure_future(entity.device.send_command({"fanSpeed": "low"}))
    call = await set_range(cloud, entity)
    await cloud.run(3)
    assert fan.exception() is None and call.exception() is None
    cloud.read_error = None
    await cloud.run(130)
    (fan_at, fan_sent), (range_at, range_sent) = [p for p in cloud.posts if p[0] > sent]
    assert fan_sent == {"fanSpeed": "low"}
    assert range_sent == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}
    assert range_at - fan_at >= 100  # The wait starts again after a fan command.


async def test_a_range_that_waits_needs_no_read_yet(coordinator, cloud):
    entity, sent = await fell_back(coordinator, cloud)
    cloud.read_error = KumoCloudConnectionError("failed")
    reads = len(cloud.reads)
    call = await set_range(cloud, entity)
    assert call.exception() is None and len(cloud.reads) == reads
    cloud.read_error = None
    await cloud.run(110)
    assert cloud.posts[-1][1] == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}


async def test_a_refused_range_does_not_take_a_newer_call_with_it(
    coordinator, cloud, monkeypatch, api
):
    """Cool from the app is pushed while the unit is read, and gets its own setpoint."""
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts = len(cloud.posts)
    gate = asyncio.Event()

    async def slow(*args, **kwargs):
        await gate.wait()
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", slow)
    first = await set_range(cloud, entity)
    cloud.report(cloud.t, 17, 22, mode="cool")
    coordinator.apply_push_update(LIVING, {
        "operationMode": "cool", "power": 1, "spCool": 22,
        "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
    })
    assert entity.hvac_mode == "cool"
    second = asyncio.ensure_future(entity.async_set_temperature(temperature=73))
    await cloud.run(1)
    gate.set()
    await cloud.run(8)
    assert "meant for heat_cool" in str(first.exception())
    assert second.exception() is None
    assert [c for _, c in cloud.posts[posts:]] == [{"spHeat": 17, "spCool": 23}]


@pytest.mark.parametrize("wait", [70, 130, 170])
async def test_a_setpoint_for_the_mode_shown_is_not_refused(coordinator, cloud, wait):
    """Cool from the app after a turn-on: a cool setpoint is not a heat_cool one."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 60, 17, 22, mode="cool")
    await cloud.run(60)
    await coordinator.async_refresh_device(LIVING)
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    assert entity.hvac_mode == "cool"
    await cloud.run(wait - 65)
    posts = len(cloud.posts)
    call = asyncio.ensure_future(entity.async_set_temperature(temperature=73))
    await cloud.run(3)
    assert call.exception() is None
    assert [c for _, c in cloud.posts[posts:]] == [{"spHeat": 17, "spCool": 23}]


@pytest.mark.parametrize("answer", ["none", "no mode"])
async def test_a_range_is_refused_if_the_unit_can_not_be_read(coordinator, cloud, answer):
    """It may have been turned off since the last read."""
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts = len(cloud.posts)
    if answer == "none":
        cloud.read_error = KumoCloudConnectionError("failed")
    else:
        cloud.report(cloud.t, None, None, mode=None, power=None)
    call = await set_range(cloud, entity)
    assert "could not be read" in str(call.exception())
    assert len(cloud.posts) == posts


async def test_an_off_asked_for_during_the_read_takes_the_range_along(
    coordinator, cloud, monkeypatch, api
):
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts = len(cloud.posts)
    gate = asyncio.Event()

    async def slow(*args, **kwargs):
        await gate.wait()
        return {**await cloud.get(*args, **kwargs), "operationMode": "off", "power": 0}

    monkeypatch.setattr(api, "get_device_details", slow)
    call = await set_range(cloud, entity)
    await cloud.send(entity.device, {"operationMode": "off"}, ())
    gate.set()
    await cloud.run(8)
    assert call.done() and call.exception() is None
    assert [c for _, c in cloud.posts[posts:]] == [
        {"operationMode": "off", "spHeat": 16.5, "spCool": 25}
    ]


@pytest.mark.parametrize("fell_back_first", [False, True])
async def test_the_same_setpoints_right_after_a_turn_on(coordinator, cloud, fell_back_first):
    """A report just after the turn-on can be from before it: they wait, the cloud refuses
    them until the unit is on. An off after it had fallen back to cool is someone's."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    if fell_back_first:
        cloud.report(sent + 3, 17, 24.5, mode="cool")
        cloud.report(sent + 9, 17, 24.5, mode="off", power=0)
    else:
        cloud.report(sent + 3, 17, 24.5, mode="off", power=0)
    await cloud.run(8)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(4)
    posts = len(cloud.posts)
    call = await cloud.send(device, {"spHeat": 17, "spCool": 24.5})
    await cloud.run(4)
    assert (call.exception() is None) is not fell_back_first
    assert len(cloud.posts) == posts
    if not fell_back_first:
        cloud.report(cloud.t, 17, 24.5)
        cloud.report(sent + 30, 17, 24.5)
        await cloud.run(20)
        assert [c for _, c in cloud.posts[posts:]] == [{"spHeat": 17, "spCool": 24.5}]


async def test_a_range_goes_with_the_mode_after_one_more_read(coordinator, cloud):
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    reads = len(cloud.reads)
    call = await set_range(cloud, entity)
    assert call.exception() is None
    assert cloud.posts[-1][1] == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}
    assert cloud.reads[reads] <= cloud.posts[-1][0]


@pytest.mark.parametrize("where", ["app", "app, not seen yet", "not read", "Home Assistant"])
async def test_an_off_while_the_request_waits_stops_the_added_mode(
    coordinator, cloud, monkeypatch, api, where
):
    """The request can wait for the rate limit or a new token."""
    entity, _ = await fell_back(coordinator, cloud)
    await cloud.run(110)
    posts = len(cloud.posts)
    gate = asyncio.Event()

    async def waits(serial, commands, still_wanted=None):
        await gate.wait()
        if still_wanted is not None and not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        return await cloud.post(serial, commands, yes)

    monkeypatch.setattr(api, "send_command", waits)
    call = await set_range(cloud, entity)
    if where == "app":
        coordinator.apply_push_update(LIVING, {
            "operationMode": "off", "power": 0,
            "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
        })
    elif where == "app, not seen yet":  # Austin, 2026-12-26 22:15:55 UTC: 3 s before it went out.
        await cloud.run(7)
        cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
        await cloud.run(3)
    elif where == "not read":
        await cloud.run(10)
        cloud.read_error = KumoCloudConnectionError("failed")
    else:
        await cloud.send(entity.device, {"operationMode": "off"}, ())
    gate.set()
    await cloud.run(8)
    assert ("not be read" if where == "not read" else "meant for heat_cool") in str(call.exception())
    assert [c for _, c in cloud.posts[posts:]] == (
        [{"operationMode": "off"}] if where == "Home Assistant" else []
    )


@pytest.mark.parametrize(
    ("then", "sent"),
    [
        ("off in the app", False), ("off in the app, pushed", False),
        ("off before the call", True), ("still running", True), ("not read", True),
        ("cool in the app", True),
    ],
)
async def test_a_mode_that_waited_does_not_undo_a_newer_off(
    coordinator, cloud, monkeypatch, api, then, sent
):
    """A mode asked for here waits, as for the rate limit. An off made elsewhere after it wins."""
    device = await start(coordinator, cloud, mode="cool")
    await cloud.run(10)
    if then == "off before the call":  # No read showed it yet. The call here is newer.
        cloud.report(cloud.t, 18, 24, mode="off", power=0)
        await cloud.run(3)
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(5)
    if then.startswith("off in the app"):
        cloud.report(cloud.t, 18, 24, mode="off", power=0)
    elif then == "cool in the app":
        cloud.report(cloud.t, 18, 22, mode="cool")
    elif then == "not read":
        cloud.read_error = KumoCloudConnectionError("failed")
    if then == "off in the app, pushed":
        coordinator.apply_push_update(LIVING, {
            "operationMode": "off", "power": 0,
            "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
        })
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert [c["operationMode"] for _, c in cloud.posts] == (["heat"] if sent else [])
    if not sent:
        assert "turned off elsewhere" in str(call.exception())
        assert device.device_data["power"] == 0


async def test_a_fan_change_with_a_mode_that_is_dropped_is_not_sent_forever(
    coordinator, cloud, monkeypatch, api
):
    device = await start(coordinator, cloud, mode="cool")
    await cloud.send(device, {"fanSpeed": "low"}, ())
    calls = [  # Both wait for the gap between requests, and go out as one.
        await cloud.send(device, {"operationMode": "heat"}),
        await cloud.send(device, {"fanSpeed": "quiet"}, ()),
    ]
    gate, posts = gated(cloud, monkeypatch, api), len(cloud.posts)
    await cloud.run(4)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(4)
    gate.set()
    await cloud.run(4)
    assert "turned off elsewhere" in str(calls[0].exception())
    assert calls[1].exception() is None
    assert [c for _, c in cloud.posts[posts:]] == [{"fanSpeed": "quiet"}]


async def test_a_unit_that_was_off_is_turned_on_after_a_wait(
    coordinator, cloud, monkeypatch, api
):
    """A routine report gives the same off a newer date."""
    device = await start(coordinator, cloud, mode="off")
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(5)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert call.exception() is None and cloud.posts[-1][1]["operationMode"] == "auto"


@pytest.mark.parametrize("cut_off", [False, True])
async def test_a_mode_behind_an_off_from_here_goes_out(
    coordinator, cloud, monkeypatch, api, cut_off
):
    """The off is dated after the call behind it, but it is this side's own."""
    device = await start(coordinator, cloud, mode="cool")
    gate = gated(cloud, monkeypatch, api)
    if cut_off:
        api.send_results = [KumoCloudUncertainError("timed out")]
    await cloud.send(device, {"operationMode": "off"}, ())
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(8)
    gate.set()
    await cloud.run(0.4)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(12)
    assert call.exception() is None and cloud.posts[-1][1]["operationMode"] == "heat"


async def test_a_mode_right_after_a_turn_on_is_not_taken_for_undoing_an_off(
    coordinator, cloud, monkeypatch, api
):
    """In 28 of 156 turn-ons the next report still said off."""
    device = await start(coordinator, cloud, mode="off")
    await cloud.send(device, {"operationMode": "cool"})
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(7)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert call.exception() is None
    assert [c["operationMode"] for _, c in cloud.posts] == ["cool", "heat"]


async def test_off_and_on_again_within_seconds(coordinator, cloud):
    """A push from before the off takes its place, and the unit's own off report is
    dated after the turn-on, which only waits for the gap."""
    device = await start(coordinator, cloud, mode="cool")
    await cloud.send(device, {"operationMode": "off"}, ())
    await cloud.run(1)
    coordinator.apply_push_update(LIVING, {
        "operationMode": "cool", "power": 1,
        "updatedAt": datetime.fromtimestamp(cloud.wall + cloud.t, UTC).isoformat(),
    })
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(2)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(5)
    assert call.exception() is None
    assert [c["operationMode"] for _, c in cloud.posts] == ["off", "heat"]


async def test_an_older_turn_on_is_not_shown_over_the_off_that_dropped_a_mode(
    coordinator, cloud, monkeypatch, api
):
    device = await start(coordinator, cloud, mode="cool")
    await cloud.send(device, {"operationMode": "heat"})
    cloud.report(cloud.t + 1, 18, 24, mode="heat")
    await cloud.run(3)
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "cool"})
    await cloud.run(7)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(1)
    assert "turned off elsewhere" in str(call.exception())
    assert device.device_data["power"] == 0 and LIVING not in coordinator._checks


async def test_a_repair_that_waited_does_not_undo_an_off_not_seen_yet(
    coordinator, cloud, monkeypatch, api
):
    """The check sends heat_cool again to a unit that fell back to cool; that request waits."""
    entity, sent = await fell_back(coordinator, cloud)
    gate, posts = gated(cloud, monkeypatch, api), len(cloud.posts)
    await cloud.run(sent + 185 - cloud.t)
    assert coordinator._deliveries
    cloud.report(cloud.t, 17, 24.5, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(300)
    await coordinator.async_refresh_device(LIVING)
    assert len(cloud.posts) == posts and entity.hvac_mode == "off"


@pytest.mark.parametrize("cut_off", [False, True])
async def test_an_off_soon_after_a_change_between_running_modes_wins(
    coordinator, cloud, monkeypatch, api, cut_off
):
    """Only after a turn-on can a late report still say off."""
    device = await start(coordinator, cloud, mode="cool")
    gate = gated(cloud, monkeypatch, api)
    if cut_off:
        api.send_results = [KumoCloudUncertainError("timed out")]
    await cloud.send(device, {"operationMode": "heat"})
    call = await cloud.send(device, {"operationMode": "auto"})
    gate.set()
    await cloud.run(1)
    gate.clear()
    posts = len(cloud.posts)
    await cloud.run(8)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert "turned off elsewhere" in str(call.exception())
    assert len(cloud.posts) == posts


async def test_an_off_from_here_clears_a_mode_that_still_waits(
    coordinator, cloud, monkeypatch, api
):
    device = await start(coordinator, cloud, mode="off")
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(5)
    off = await cloud.send(device, {"operationMode": "off"}, ())
    gate.set()
    await cloud.run(8)
    assert "after this was asked for" in str(call.exception()) and off.exception() is None
    assert [c for _, c in cloud.posts] == [{"operationMode": "off"}]


async def test_an_off_from_here_during_the_read_clears_the_mode_too(
    coordinator, cloud, monkeypatch, api
):
    device = await start(coordinator, cloud, mode="cool")
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(8)
    answer = asyncio.Event()

    async def slow(*args, **kwargs):
        await answer.wait()
        return await cloud.get(*args, **kwargs)

    monkeypatch.setattr(api, "get_device_details", slow)
    gate.set()
    await cloud.run(1)
    off = await cloud.send(device, {"operationMode": "off"}, ())
    answer.set()
    await cloud.run(8)
    assert "after this was asked for" in str(call.exception()) and off.exception() is None
    assert [c for _, c in cloud.posts] == [{"operationMode": "off"}]


async def test_an_off_that_never_went_out_excuses_no_later_one(
    coordinator, cloud, monkeypatch, api
):
    """Replaced by heat in one request, which is then cut off."""
    device = await start(coordinator, cloud, mode="cool")
    await cloud.send(device, {"fanSpeed": "low"}, ())
    await cloud.send(device, {"operationMode": "off"}, ())
    await cloud.send(device, {"operationMode": "heat"})
    gate = gated(cloud, monkeypatch, api)
    api.send_results = [KumoCloudUncertainError("timed out")]
    await cloud.run(4)
    call = await cloud.send(device, {"operationMode": "auto"})
    gate.set()
    await cloud.run(1)
    gate.clear()
    await cloud.run(7)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert "turned off elsewhere" in str(call.exception())


async def test_a_unit_the_read_found_running_was_not_turned_on_from_here(
    coordinator, cloud, monkeypatch, api
):
    """Off when heat was asked for, then turned on in the app. An off after that is someone's."""
    device = await start(coordinator, cloud, mode="off")
    gate = gated(cloud, monkeypatch, api)
    await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(5)
    cloud.report(cloud.t, 18, 24, mode="cool")
    await cloud.run(3)
    gate.set()
    await cloud.run(0.4)
    gate.clear()
    assert [c["operationMode"] for _, c in cloud.posts] == ["heat"]
    assert not coordinator._checks[LIVING].known_off
    call = await cloud.send(device, {"operationMode": "auto"})
    await cloud.run(7)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert "turned off elsewhere" in str(call.exception())
    assert len(cloud.posts) == 1


async def test_an_off_after_a_turn_on_that_was_still_out_wins(
    coordinator, cloud, monkeypatch, api
):
    """Off when the second mode was asked for. The first one turned the unit on since."""
    device = await start(coordinator, cloud, mode="off")
    gate = gated(cloud, monkeypatch, api)
    await cloud.send(device, {"operationMode": "heat"})
    call = await cloud.send(device, {"operationMode": "cool"})
    gate.set()
    await cloud.run(1)
    gate.clear()
    await cloud.run(3)
    cloud.report(cloud.t, 18, 24, mode="heat")
    await cloud.run(1)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(6)
    cloud.report(cloud.t, 18, 24, mode="off", power=0)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert "turned off elsewhere" in str(call.exception())
    assert [c["operationMode"] for _, c in cloud.posts] == ["heat"]


async def test_a_unit_that_left_during_the_read_gets_nothing(
    coordinator, cloud, monkeypatch, api
):
    device = await start(coordinator, cloud, mode="cool")
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"operationMode": "heat"})
    await cloud.run(8)

    async def gone(*_, **__):
        coordinator.zones = []
        raise KumoCloudConnectionError("failed")

    monkeypatch.setattr(api, "get_device_details", gone)
    gate.set()
    await cloud.run(4)
    assert "left the account" in str(call.exception()) and not cloud.posts


async def test_a_mode_that_did_not_wait_goes_out_without_a_read(coordinator, cloud):
    device = await start(coordinator, cloud, mode="cool")
    await cloud.run(50)
    cloud.reads.clear()
    await cloud.send(device, {"operationMode": "heat"})
    assert cloud.posts and not cloud.reads


async def test_a_copy_of_the_turn_on_with_power_off_is_no_off(coordinator, cloud):
    """Seen for the first time after the 30 s; later the cloud takes it back."""
    device = await turned_on(coordinator, cloud)
    sent, posts = cloud.posts[-1][0], len(cloud.posts)
    cloud.read_error = KumoCloudConnectionError("failed")
    copied = datetime.fromtimestamp(cloud.wall + sent + 0.1, UTC).isoformat()
    cloud.report(
        sent + 0.1, 17, 24.5, mode="auto", power=0, updatedAt=copied,
        realValues={"operationMode": "off"},
    )
    cloud.report(sent + 150, 17, 24.5, mode="off", power=0, updatedAt=copied)
    await cloud.run(40)
    cloud.read_error = None
    for _ in range(31):
        await coordinator.async_refresh_device(LIVING)
        assert device.device_data["power"] == 1
        await cloud.run(5)
    assert [c["operationMode"] for _, c in cloud.posts[posts:]] == ["auto"]


async def test_an_off_seen_after_the_turn_on_ends_the_watch_on_it(coordinator, cloud):
    """Then on again in cool, on the same setpoints: someone's choice, both."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 3, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 60, 17, 24.5, mode="off", power=0)
    cloud.report(sent + 70, 17, 24.5, mode="cool")
    posts = len(cloud.posts)
    for _ in range(60):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    assert len(cloud.posts) == posts
    assert device.device_data["operationMode"] == "cool"


async def off_after_the_turn_on(coordinator, cloud, how="turn on") -> tuple:
    """Austin 2026-12-25: the cloud's copy with a new updatedAt, then a report from
    before the turn-on. A range follows 5 s after it."""
    if how == "turn on":
        device = await turned_on(coordinator, cloud)
    else:
        device = await start(coordinator, cloud, 17, 24.5)
        if how == "after a range":  # So that the off is being checked.
            await cloud.send(device, {"spHeat": 17, "spCool": 24.5})
            await cloud.run(20)
        await cloud.send(device, {"operationMode": "off"}, ())
        cloud.report(cloud.t + 2, 17, 24.5, mode="off", power=0)
        await cloud.run(9.6)
        await cloud.send(device, {"operationMode": "auto", "spHeat": 17, "spCool": 24.5})
    sent = cloud.posts[-1][0]
    cloud.report(sent + 0.1, 17, 24.5, mode="auto", power=1)
    await cloud.run(1)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 1.4, 17, 24.5, mode="off", power=0)
    await cloud.run(2)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.devices[LIVING]["power"] == 0
    assert device.device_data["power"] == 1
    return device, sent, len(cloud.posts)


@pytest.mark.parametrize("wanted", [Y, {"spHeat": 17, "spCool": 24.5}])
async def test_a_range_waits_for_a_unit_that_still_reports_off(coordinator, cloud, wanted):
    device, sent, posts = await off_after_the_turn_on(coordinator, cloud)
    call = await cloud.send(device, wanted)
    await cloud.run(2)
    assert call.done() and call.exception() is None and len(cloud.posts) == posts
    assert shown(device) == tuple(wanted.values())
    cloud.report(sent + 6.5, 17, 24.5)
    cloud.report(sent + 30, 17, 24.5)
    await cloud.run(40)
    assert [c for _, c in cloud.posts[posts:]] == [wanted]


@pytest.mark.parametrize("how", ["with a range", "after a range"])
async def test_a_range_waits_however_the_unit_was_turned_on(coordinator, cloud, how):
    device, sent, posts = await off_after_the_turn_on(coordinator, cloud, how)
    await cloud.send(device, Y)
    await cloud.run(2)
    assert len(cloud.posts) == posts
    cloud.report(sent + 6.5, 17, 24.5)
    cloud.report(sent + 30, 17, 24.5)
    await cloud.run(40)
    assert [c for _, c in cloud.posts[posts:]] == [Y]


async def test_a_range_for_a_unit_that_stays_off_is_not_sent(coordinator, cloud, caplog):
    """Off in the app right after the turn-on looks the same until it stays."""
    device, sent, posts = await off_after_the_turn_on(coordinator, cloud)
    await cloud.send(device, Y)
    await cloud.run(40)
    assert len(cloud.posts) == posts and "was not sent" in caplog.text
    assert device.device_data["power"] == 0


@pytest.mark.parametrize("copy_seen", [True, False])
async def test_an_off_that_stays_ends_the_watch_on_the_turn_on(
    coordinator, cloud, copy_seen
):
    """Off in the app before the unit said it was on, then on again there, in cool."""
    if copy_seen:
        device, sent, posts = await off_after_the_turn_on(coordinator, cloud)
    else:
        device = await turned_on(coordinator, cloud)
        sent, posts = cloud.posts[-1][0], len(cloud.posts)
        cloud.report(sent + 0.8, 17, 24.5, mode="off", power=0)
    await cloud.run(35)
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["power"] == 0
    cloud.report(sent + 60, 17, 24.5, mode="cool")
    for _ in range(50):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        assert device.device_data["operationMode"] == (
            "off" if cloud.t < sent + 60 else "cool"
        )
    assert len(cloud.posts) == posts


async def test_a_unit_that_reported_off_first_is_still_put_back_in_heat_cool(
    coordinator, cloud
):
    device, sent, posts = await off_after_the_turn_on(coordinator, cloud)
    cloud.report(sent + 6.5, 17, 24.5)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(sent + 26, 17, 24.5, mode="cool")
    await cloud.run(20)
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["operationMode"] == "auto"
    await cloud.run(180)
    assert [c["operationMode"] for _, c in cloud.posts[posts:]] == ["auto"]


async def refused_after_a_turn_on(coordinator, cloud, answers: int) -> tuple:
    """Turned on in cool, and a fan call 6 s later that the cloud refuses at first."""
    device = await start(coordinator, cloud, 17, 24.5, mode="off")
    cloud.report(0.2, 17, 24.5, mode="off", power=0)
    await coordinator.async_refresh_device(LIVING)
    await cloud.send(device, {"operationMode": "cool"})
    await cloud.run(5.6)
    coordinator.api.send_results[:] = [KumoCloudRefusedError("HTTP error: 400")] * answers
    return device, await cloud.send(device, {"fanSpeed": "low"}, ())


async def test_a_command_refused_right_after_a_turn_on_is_tried_again(coordinator, cloud):
    _, call = await refused_after_a_turn_on(coordinator, cloud, 1)
    assert not call.done()
    await cloud.run(8)
    assert call.exception() is None
    assert [c for _, c in cloud.posts[1:]] == [{"fanSpeed": "low"}]


async def test_a_command_refused_for_longer_fails(coordinator, cloud):
    _, call = await refused_after_a_turn_on(coordinator, cloud, 9)
    await cloud.run(15)
    assert "400" in str(call.exception()) and len(cloud.posts) == 1
    assert len(coordinator.api.send_results) == 7  # tried twice


@pytest.mark.parametrize(
    "commands", [{"operationMode": "heat"}, {"fanSpeed": "low"}], ids=["mode", "after off"]
)
async def test_not_every_refused_command_is_tried_again(coordinator, cloud, commands):
    """A mode is not refused for a unit being off, and an off is not a turn-on."""
    device, call = await refused_after_a_turn_on(coordinator, cloud, 0)
    await cloud.run(6)
    if "fanSpeed" in commands:
        await cloud.send(device, {"operationMode": "off"}, ())
        await cloud.run(5)
    else:
        await cloud.send(device, {"operationMode": "cool"})
        await cloud.run(5)
    coordinator.api.send_results[:] = [KumoCloudRefusedError("HTTP error: 400")] * 2
    call = await cloud.send(device, commands, ())
    await cloud.run(1)
    assert "400" in str(call.exception()) and len(coordinator.api.send_results) == 1


async def test_a_command_is_not_tried_again_after_a_shutdown(coordinator, cloud):
    _, call = await refused_after_a_turn_on(coordinator, cloud, 1)
    coordinator._shut_down = True
    await cloud.run(8)
    assert call.done() and call.exception() is not None and len(cloud.posts) == 1


async def test_a_command_is_not_tried_again_for_a_unit_that_left(coordinator, cloud, api):
    _, call = await refused_after_a_turn_on(coordinator, cloud, 1)
    api.zones = []
    await coordinator._async_update_data()
    await cloud.run(8)
    assert call.done() and len(cloud.posts) == 1


async def test_off_does_not_wait_for_a_command_that_is_tried_again(coordinator, cloud):
    device, call = await refused_after_a_turn_on(coordinator, cloud, 1)
    await cloud.send(device, {"operationMode": "off"}, ())
    await cloud.run(1)
    assert "400" in str(call.exception())
    await cloud.run(5)
    assert [c for _, c in cloud.posts[1:]] == [{"operationMode": "off"}]


async def test_a_waiting_range_does_not_replace_a_mode_chosen_elsewhere(
    coordinator, cloud, caplog
):
    """Turned on in the app with its own setpoint, after the cloud dropped our turn-on."""
    device = await turned_on(coordinator, cloud)
    at = cloud.t
    took = datetime.fromtimestamp(cloud.wall + at, UTC).isoformat()
    off = {"mode": "off", "power": 0, "updatedAt": took}
    cloud.report(at, 17, 24.5, **{**off, "mode": "auto"}, realValues={"operationMode": "off"})
    await cloud.run(1)
    await coordinator.async_refresh_device(LIVING)
    cloud.report(at + 2, 17, 24.5, **off)
    await cloud.run(5)
    await coordinator.async_refresh_device(LIVING)
    await cloud.send(device, X)
    posts = len(cloud.posts)
    cloud.report(at + 40, 17, 22, mode="cool")
    for _ in range(60):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    assert len(cloud.posts) == posts and "was not sent" in caplog.text
    assert (device.device_data["operationMode"], *shown(device)) == ("cool", 17, 22)


async def test_a_running_mode_the_cloud_still_holds_is_read_late_enough(coordinator, cloud):
    """Unlike an off it leaves updatedAt alone, so its copy looks like an old record."""
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, X)
    cloud.report(5, 17, 25)
    await cloud.run(107)
    await coordinator.async_refresh_device(LIVING)
    at = cloud.t + 0.1
    before = datetime.fromtimestamp(cloud.wall + 5, UTC).isoformat()
    cloud.report(
        at, 17, 25, mode="cool", updatedAt=before, realValues={"operationMode": "autoCool"}
    )
    cloud.report(at + 151, 17, 25, updatedAt=before)
    await cloud.send(device, {"operationMode": "cool"}, ())
    for _ in range(35):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    assert [c["operationMode"] for _, c in cloud.posts[1:]] == ["cool", "cool"]


async def test_a_mode_undone_late_is_read_after_the_cloud_gave_up(coordinator, cloud):
    """An off 100 s after a heat_cool command is first read after 30 s. A command the
    cloud still holds then is read again once the cloud cannot hold it any more."""
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, X)
    cloud.report(5, 17, 25)
    await cloud.run(100)
    await coordinator.async_refresh_device(LIVING)
    at = cloud.t + 0.1
    copied = datetime.fromtimestamp(cloud.wall + at, UTC).isoformat()
    cloud.report(
        at, 17, 25, mode="off", power=0, updatedAt=copied,
        realValues={"operationMode": "autoCool", "power": 1},
    )
    cloud.report(at + 151, 17, 25, mode="autoCool", updatedAt=copied)
    await cloud.send(device, {"operationMode": "off"}, ())
    await cloud.run(175)
    assert [c["operationMode"] for _, c in cloud.posts[1:]] == ["off", "off"]


# ---- the five sequences of the review of PR 26 ---------------------------------
# Each one a delayed command that must not go out: to a unit that left, over a newer
# choice made elsewhere, or into an invalid range.

FIRST = {"spHeat": 17, "spCool": 25}
SECOND = {"spHeat": 19, "spCool": 26}


@pytest.mark.parametrize("back", [False, True])
async def test_a_range_released_while_the_unit_leaves_is_not_sent(
    coordinator, cloud, monkeypatch, api, back
):
    """The hold released the range, the request waits (a 429, a new token), and the unit
    leaves the account, perhaps to come back under the same serial: the old request is
    not the new unit's."""
    await pair(coordinator, cloud, second=SECOND)
    gate = gated(cloud, monkeypatch, api)
    cloud.report(20, 17, 25)
    await cloud.run(15)
    assert LIVING in coordinator._deliveries
    assert [c for _, c in cloud.posts] == [X]
    zones = api.zones
    api.zones = []
    await coordinator._async_update_data()
    assert LIVING not in coordinator.devices
    if back:
        api.zones = zones
        await coordinator._async_update_data()
        assert LIVING in coordinator.devices
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [X]
    assert LIVING not in coordinator._deliveries
    assert not coordinator._held(LIVING)


async def test_heat_from_elsewhere_after_a_confirmed_off_ends_the_off_check(coordinator, cloud):
    """A read shows heat on its way from elsewhere (off still in realValues), then the
    unit reports heat: that is someone's choice, not the late heat_cool command."""
    device = await start(coordinator, cloud, 18, 24)
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    await cloud.send(device, FIRST)
    cloud.report(5, 17, 25)
    await cloud.run(9.6)
    await cloud.send(device, {"operationMode": "off"}, ())
    cloud.report(15, 17, 25, mode="off", power=0)
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    assert entity.hvac_mode == "off"
    assert coordinator._checks[LIVING].confirmed
    cloud.report(
        30, 17, 25, mode="heat", power=1, realValues={"operationMode": "off", "power": 0}
    )
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.devices[LIVING]["realValues"]["power"] == 0
    cloud.report(38, 17, 25, mode="heat", power=1)
    await cloud.run(65)
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["operationMode"] == "heat"
    shown_mode = entity.hvac_mode
    await cloud.run(45)
    assert ([c for _, c in cloud.posts], shown_mode) == (
        [FIRST, {"operationMode": "off"}], "heat"
    )


async def repair_waits(coordinator, cloud, monkeypatch, api, commands, heat, cool):
    """The check finds the command lost at 181 s; its repair waits (a 429, a new token)."""
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, commands)
    cloud.report(5, heat, cool)
    cloud.report(60, 18, 24)
    await cloud.run(170)
    gate = gated(cloud, monkeypatch, api)
    await cloud.run(12)
    assert LIVING in coordinator._deliveries
    assert len(cloud.posts) == 1
    return device, gate


async def test_a_repair_is_checked_against_the_other_setpoint_before_it_goes(
    coordinator, cloud, monkeypatch, api, caplog
):
    """Heat 21 is to be sent again; meanwhile cool went to 20 in the app. 21 with 20 is
    no range: the repair is not sent, and the check ends."""
    device, gate = await repair_waits(
        coordinator, cloud, monkeypatch, api, {"spHeat": 21}, 21, 24
    )
    cloud.report(184, 18, 20)
    await cloud.run(5)
    assert coordinator.apply_push_update(
        LIVING, {"spCool": 20, "updatedAt": cloud_stamp(cloud, 184)}
    )
    assert coordinator.devices[LIVING]["spCool"] == 20
    with caplog.at_level(logging.WARNING):
        gate.set()
        await cloud.run(5)
        assert len(cloud.posts) == 1
        await cloud.run(300)
    assert len(cloud.posts) == 1
    assert caplog.text.count("invalid range") == 1
    assert LIVING not in coordinator._checks
    assert shown(device) == (18, 20)


async def test_a_repair_that_waited_reads_the_unit_first(coordinator, cloud, monkeypatch, api):
    """The app set 20-27 after the read that decided the repair, and nothing pushed it."""
    device, gate = await repair_waits(coordinator, cloud, monkeypatch, api, FIRST, 17, 25)
    cloud.report(184, 20, 27)
    await cloud.run(5)
    gate.set()
    await cloud.run(5)
    assert [c for _, c in cloud.posts] == [FIRST]
    await cloud.run(60)
    assert [c for _, c in cloud.posts] == [FIRST]
    assert LIVING not in coordinator._checks
    assert shown(device) == (20, 27)


async def test_a_held_range_gives_way_to_a_range_set_in_the_app(coordinator, cloud, caplog):
    """Neither of the app's setpoints is one Home Assistant sent or the unit had."""
    device, _ = await pair(coordinator, cloud, second=SECOND)
    cloud.report(50, 20, 27)
    with caplog.at_level(logging.WARNING):
        await cloud.run(70)
    assert shown(device) == (20, 27)
    assert "changed on the unit elsewhere" in caplog.text
    await cloud.run(60)
    assert [c for _, c in cloud.posts] == [X]


async def test_a_range_from_the_app_drops_what_waits_for_good(coordinator, cloud):
    """A late report with the setpoints sent before does not bring the held range back."""
    device, _ = await pair(coordinator, cloud, second=SECOND)
    cloud.report(50, 20, 27)
    cloud.report(53, 17, 25)
    await cloud.run(130)
    assert [c for _, c in cloud.posts] == [X]
    await coordinator.async_refresh_device(LIVING)
    assert shown(device) == (17, 25)


async def test_a_setpoint_the_unit_had_minutes_ago_is_no_change_from_the_app(
    coordinator, cloud
):
    """16-27 was reported 3 minutes before the first range: back for a moment, it is a
    late report, and what waits still goes out."""
    device = await start(coordinator, cloud, 16, 27)
    cloud.report(60, 18, 24)
    await cloud.run(61)
    await coordinator.async_refresh_device(LIVING)
    await cloud.run(120)
    sent = cloud.t
    await cloud.send(device, X)
    cloud.report(sent + 5, 17, 25)
    await cloud.run(9.6)
    await cloud.send(device, SECOND)
    cloud.report(sent + 50, 16, 27)
    await cloud.run(130)
    assert [c for _, c in cloud.posts] == [X, SECOND]


async def test_a_range_from_the_app_seen_before_the_call_does_not_drop_it(coordinator, cloud):
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, X)
    cloud.report(5, 17, 25)
    cloud.report(8, 20, 27)
    await cloud.run(8.6)
    await coordinator.async_refresh_device(LIVING)
    await cloud.send(device, SECOND)
    assert [c for _, c in cloud.posts] == [X]
    await cloud.run(130)
    assert [c for _, c in cloud.posts] == [X, SECOND]


async def test_a_released_range_is_read_for_before_it_goes(
    coordinator, cloud, monkeypatch, api, caplog
):
    """Released, then held up (a 429, a new token); the app's range comes meanwhile."""
    device, _ = await pair(coordinator, cloud, second=SECOND)
    gate = gated(cloud, monkeypatch, api)
    cloud.report(20, 17, 25)
    await cloud.run(12)
    assert LIVING in coordinator._deliveries
    cloud.report(cloud.t, 20, 27)
    await cloud.run(5)
    with caplog.at_level(logging.WARNING):
        gate.set()
        await cloud.run(4)
    assert [c for _, c in cloud.posts] == [X]
    assert "changed on the unit elsewhere" in caplog.text
    assert shown(device) == (20, 27)


async def test_a_mode_that_took_a_released_range_along_still_goes_without_it(
    coordinator, cloud, monkeypatch, api
):
    """Cool takes the held range along, and waits; the app sets a range meanwhile. Cool
    goes out with the setpoints the unit has, not the held ones."""
    device, _ = await pair(coordinator, cloud, second=SECOND)
    gate = gated(cloud, monkeypatch, api)
    await cloud.send(device, {"operationMode": "cool"})
    assert LIVING in coordinator._deliveries
    cloud.report(cloud.t, 20, 27)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [
        X, {"operationMode": "cool", "spHeat": 20, "spCool": 27}
    ]


async def test_a_repair_whose_read_fails_is_tried_later_and_ends(
    coordinator, cloud, monkeypatch, api
):
    """The unit can not be read right before the repair: it does not go out blind. The
    check's own retries follow, and it ends."""
    _, gate = await repair_waits(coordinator, cloud, monkeypatch, api, FIRST, 17, 25)
    await cloud.run(3)
    cloud.read_error = KumoCloudConnectionError("Request timeout")
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [FIRST]
    assert coordinator._checks[LIVING].retries == 1
    await cloud.run(200)
    assert [c for _, c in cloud.posts] == [FIRST]
    assert LIVING not in coordinator._checks


# ---- round 1 of the review of these fixes ------------------------------------------


async def test_a_bound_not_asked_for_follows_the_app_while_the_other_waits(
    coordinator, cloud
):
    """Only heat 16 was asked for. Cool 27 from the app is no reason to drop it: cool is
    kept at what the unit has, and that is now 27."""
    _, call = await pair(coordinator, cloud, second={"spHeat": 16})
    cloud.report(30, 17, 27)
    await cloud.run(130)
    assert call.done() and call.exception() is None
    assert cloud.posts[1][1] == {"spHeat": 16, "spCool": 27}


async def test_a_released_heat_goes_with_the_cool_set_in_the_app_meanwhile(
    coordinator, cloud, monkeypatch, api
):
    """The same rule once released, while the request waits (a 429, a new token): the
    kept cool is what the unit has when it goes, not when the request was built."""
    await pair(coordinator, cloud, second={"spHeat": 16})
    gate = gated(cloud, monkeypatch, api)
    cloud.report(20, 17, 25)
    await cloud.run(12)
    assert LIVING in coordinator._deliveries
    cloud.report(cloud.t, 17, 27)
    await cloud.run(3)
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [X, {"spHeat": 16, "spCool": 27}]


async def test_a_kept_cool_that_leaves_no_range_stops_the_held_heat(
    coordinator, cloud, caplog
):
    """Cool, kept for heat 16, went to 16 in the app: 16-16 is no range, and nothing goes
    out. The heat the app shows (15.5) is one the unit had."""
    await pair(coordinator, cloud, second={"spHeat": 16}, heat=15.5, cool=24)
    cloud.report(30, 15.5, 16)
    with caplog.at_level(logging.WARNING):
        await cloud.run(130)
    assert [c for _, c in cloud.posts] == [X]
    assert "invalid range (spHeat 16 is not below spCool 16)" in caplog.text


def push(coordinator, cloud, heat, cool) -> None:
    """The app's range, pushed (the cloud's record has it too)."""
    cloud.report(cloud.t, heat, cool)
    assert coordinator.apply_push_update(
        LIVING, {"spHeat": heat, "spCool": cool, "updatedAt": cloud_stamp(cloud, cloud.t)}
    )


async def test_a_mode_that_took_a_held_heat_along_keeps_the_apps_range(
    coordinator, cloud, monkeypatch, api
):
    """Cool takes the held heat along, and fills in the kept cool; the request waits. The
    app sets 20-27 meanwhile: the held heat stays out, and cool goes with the app's
    range, not with the cool filled in before."""
    device, _ = await pair(coordinator, cloud, second={"spHeat": 16})
    gate = gated(cloud, monkeypatch, api)
    await cloud.send(device, {"operationMode": "cool"})
    assert LIVING in coordinator._deliveries
    push(coordinator, cloud, 20, 27)
    await cloud.run(1)
    assert shown(device) == (20, 27)
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [
        X, {"operationMode": "cool", "spHeat": 20, "spCool": 27}
    ]


async def test_a_range_from_the_app_shows_while_the_released_one_waits(
    coordinator, cloud, monkeypatch, api
):
    """Dropped at the push, not when the request comes to its last look."""
    device, _ = await pair(coordinator, cloud, second=SECOND)
    gate = gated(cloud, monkeypatch, api)
    cloud.report(20, 17, 25)
    await cloud.run(12)
    assert LIVING in coordinator._deliveries
    push(coordinator, cloud, 20, 27)
    assert shown(device) == (20, 27)
    assert not {"spHeat", "spCool"} & coordinator._pending_keys(LIVING)
    gate.set()
    await cloud.run(4)
    assert [c for _, c in cloud.posts] == [X]


async def test_a_mode_from_the_app_seen_by_an_off_repairs_own_read_ends_the_check(
    coordinator, cloud, monkeypatch, api
):
    """A confirmed off is undone by the late heat_cool command; the off is sent again,
    and waits. Its last look finds heat on its way from the app (off still in
    realValues), and the next read heat taken. The repair never went out, so that heat
    is nobody's copy of it: the check ends, and no off follows."""
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, FIRST)
    cloud.report(5, 17, 25)
    await cloud.run(9.6)
    await cloud.send(device, {"operationMode": "off"}, ())
    cloud.report(15, 17, 25, mode="off", power=0)
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator._checks[LIVING].confirmed
    gate = gated(cloud, monkeypatch, api)
    cloud.report(cloud.t, 17, 25)  # running again: the late heat_cool command
    for _ in range(40):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        if LIVING in coordinator._deliveries:
            break
    assert LIVING in coordinator._deliveries
    assert len(cloud.posts) == 2
    await cloud.run(3)
    at = cloud.t
    cloud.report(
        at, 17, 25, mode="heat", power=1, updatedAt=cloud_stamp(cloud, at),
        realValues={"operationMode": "off", "power": 0},
    )

    async def then_taken(serial, *, once=False, timeout=30):
        record = await cloud.get(serial, once=once, timeout=timeout)
        if record.get("realValues"):
            # Right after that read the unit reports heat: every read from now on.
            later = cloud.t + 0.2
            cloud.report(cloud.t, 17, 25, mode="heat", updatedAt=cloud_stamp(cloud, later))
        return record

    monkeypatch.setattr(api, "get_device_details", then_taken)
    gate.set()
    await cloud.run(0.4)
    assert LIVING not in coordinator._checks
    for _ in range(40):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
    assert [c for _, c in cloud.posts] == [FIRST, {"operationMode": "off"}]
    assert device.device_data["operationMode"] == "heat"


async def test_a_read_for_a_unit_that_left_and_came_back_is_not_kept(
    coordinator, cloud, monkeypatch, api
):
    """The last look's read is still out when the unit leaves the account and comes back
    under the same serial: what it brings is the old unit's, and is not kept."""
    await pair(coordinator, cloud, second=SECOND)
    gate = gated(cloud, monkeypatch, api)
    cloud.report(20, 17, 25)
    await cloud.run(12)
    assert LIVING in coordinator._deliveries
    reading, answer = asyncio.Event(), asyncio.Event()

    async def slow(serial, *, once=False, timeout=30):
        if once:
            reading.set()
            await answer.wait()
        return await cloud.get(serial, once=once, timeout=timeout)

    monkeypatch.setattr(api, "get_device_details", slow)
    gate.set()
    await cloud.run(1)
    assert reading.is_set() and [c for _, c in cloud.posts] == [X]
    zones = api.zones
    api.zones = []
    await coordinator._async_update_data()
    api.zones = zones
    await coordinator._async_update_data()
    assert LIVING in coordinator.devices
    record = dict(coordinator.devices[LIVING])
    read_at, last_send = coordinator._read_at.get(LIVING), coordinator._last_send.get(LIVING)
    cloud.report(cloud.t, 20, 27)
    answer.set()
    await cloud.run(2)
    assert [c for _, c in cloud.posts] == [X]
    assert LIVING not in coordinator._deliveries
    assert coordinator.devices[LIVING] == record
    assert coordinator._read_at.get(LIVING) == read_at
    assert coordinator._last_send.get(LIVING) == last_send


async def test_an_off_does_not_wait_for_a_read_with_a_held_range(
    coordinator, cloud, monkeypatch, api
):
    """Off takes the held range along. It goes at once, even if the unit can not be read
    then: an off always wins."""
    await pair(coordinator, cloud, second=SECOND)
    hang = asyncio.Event()

    async def stuck(serial, *, once=False, timeout=30):
        if once:
            await hang.wait()
        return await cloud.get(serial, once=once, timeout=timeout)

    monkeypatch.setattr(api, "get_device_details", stuck)
    call = await cloud.send(device_of(coordinator), {"operationMode": "off"}, ())
    await cloud.run(2)
    assert [c for _, c in cloud.posts] == [X, {**SECOND, "operationMode": "off"}]
    hang.set()  # The call itself waits for the read after it.
    await cloud.run(2)
    assert call.done() and call.exception() is None


def device_of(coordinator) -> KumoCloudDevice:
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


# ---- round 2 of the review ----------------------------------------------------------


async def two_reads_after_commands(coordinator, cloud, monkeypatch, api) -> tuple:
    """Two fan changes; the read after each is still out when the next one starts."""
    device = await start(coordinator, cloud)
    answer, started = asyncio.Event(), []

    async def slow(serial, *, once=False, timeout=30):
        if once:
            started.append(cloud.t)
            await answer.wait()
        return await cloud.get(serial, once=once, timeout=timeout)

    monkeypatch.setattr(api, "get_device_details", slow)
    await cloud.send(device, {"fanSpeed": "low"}, ())
    await cloud.run(2)
    first = coordinator._read_backs[LIVING]
    await cloud.send(device, {"fanSpeed": "high"}, ())
    await cloud.run(7)
    assert len(cloud.posts) == 2 and len(started) == 2
    second = coordinator._read_backs[LIVING]
    assert first is not second and not first.done()
    return answer, first, second


async def test_a_read_after_a_command_does_not_reach_a_unit_that_came_back(
    coordinator, cloud, monkeypatch, api
):
    answer, first, second = await two_reads_after_commands(
        coordinator, cloud, monkeypatch, api
    )
    zones = api.zones
    api.zones = []
    await coordinator._async_update_data()
    api.zones = zones
    await coordinator._async_update_data()
    record = dict(coordinator.devices[LIVING])
    cloud.report(cloud.t, 20, 27)
    answer.set()
    await cloud.run(2)
    assert first.done() and second.done()
    assert coordinator.devices[LIVING] == record


async def test_shutdown_ends_every_read_after_a_command(coordinator, cloud, monkeypatch, api):
    answer, first, second = await two_reads_after_commands(
        coordinator, cloud, monkeypatch, api
    )
    await coordinator.async_shutdown()
    try:
        assert first.done() and second.done()
    finally:
        answer.set()


async def test_a_repair_stopped_by_its_own_read_is_judged_on_that_read(
    coordinator, cloud, monkeypatch, api
):
    """The read right before the repair finds the app's 20-27; the next report is the
    old 18-24 again, as the adapter can bring back. The check goes by the read that
    stopped the repair: the app's choice, and no repair after it."""
    _, gate = await repair_waits(coordinator, cloud, monkeypatch, api, FIRST, 17, 25)
    cloud.report(184, 20, 27)
    await cloud.run(5)

    async def then_old(serial, *, once=False, timeout=30):
        record = await cloud.get(serial, once=once, timeout=timeout)
        if once and record.get("spHeat") == 20:
            cloud.report(cloud.t, 18, 24, updatedAt=cloud_stamp(cloud, cloud.t + 0.2))
        return record

    monkeypatch.setattr(api, "get_device_details", then_old)
    gate.set()
    await cloud.run(2)
    assert LIVING not in coordinator._checks
    await cloud.run(120)
    assert [c for _, c in cloud.posts] == [FIRST]


async def test_a_repair_stopped_by_its_own_read_is_judged_on_it_with_a_fan_change_waiting(
    coordinator, cloud, monkeypatch, api
):
    """As above, and a fan change is asked for while that read is out: the read is
    still judged, not set aside for a later one that finds the old 18-24."""
    device, gate = await repair_waits(coordinator, cloud, monkeypatch, api, FIRST, 17, 25)
    cloud.report(184, 20, 27)
    await cloud.run(5)
    check, fan = coordinator._checks[LIVING], []

    async def then_old(serial, *, once=False, timeout=30):
        if once and not fan:
            fan.append(asyncio.ensure_future(device.send_command({"fanSpeed": "low"}, [])))
            await asyncio.sleep(0)
        record = await cloud.get(serial, once=once, timeout=timeout)
        if once and len(fan) == 1 and record.get("spHeat") == 20:
            fan.append(None)
            cloud.report(cloud.t, 18, 24, updatedAt=cloud_stamp(cloud, cloud.t + 0.2))
        return record

    monkeypatch.setattr(api, "get_device_details", then_old)
    gate.set()
    await cloud.run(2)
    assert LIVING not in coordinator._checks and not check.target
    for _ in range(200):  # Before the fix 17-25 went out again at about 1000 s.
        await cloud.run(5)
    assert fan[0].done() and fan[0].exception() is None
    assert [c for _, c in cloud.posts] == [FIRST, {"fanSpeed": "low"}]


async def test_a_pending_heat_with_power_off_is_no_copy_of_our_off(
    coordinator, cloud, monkeypatch, api
):
    """Our off is sent again and is out, its answer not in. A read shows heat from the
    app on its way, the unit still at power 0: that is not the copy of our off."""
    device = await start(coordinator, cloud, 18, 24)
    await cloud.send(device, FIRST)
    cloud.report(5, 17, 25)
    await cloud.run(9.6)
    await cloud.send(device, {"operationMode": "off"}, ())
    cloud.report(15, 17, 25, mode="off", power=0)
    await cloud.run(10)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator._checks[LIVING].confirmed
    answer = asyncio.Event()

    async def held(serial, commands, still_wanted):
        result = await cloud.post(serial, commands, still_wanted)
        await answer.wait()
        return result

    monkeypatch.setattr(api, "send_command", held)
    cloud.report(cloud.t, 17, 25)  # running again: the late heat_cool command
    for _ in range(40):
        await cloud.run(5)
        await coordinator.async_refresh_device(LIVING)
        if len(cloud.posts) == 3:
            break
    assert cloud.posts[2][1]["operationMode"] == "off"
    at = cloud.t
    cloud.report(
        at, 17, 25, mode="heat", power=0, updatedAt=cloud_stamp(cloud, at),
        realValues={"operationMode": "off"},
    )
    await cloud.run(0.4)
    await coordinator.async_refresh_device(LIVING)
    try:
        assert LIVING not in coordinator._checks
    finally:
        answer.set()
        await cloud.run(2)


async def test_shutdown_during_the_read_for_heat_cool_refuses_the_range(
    coordinator, cloud, monkeypatch, api
):
    """The range waited, the unit fell out of heat_cool meanwhile, and the read before
    heat_cool goes along is cut short by a shutdown: nothing went out."""
    device = await turned_on(coordinator, cloud)
    sent = cloud.posts[-1][0]
    cloud.report(sent + 20, 17, 24.5)
    await cloud.run(112)
    await coordinator.async_refresh_device(LIVING)
    posts, gate = len(cloud.posts), gated(cloud, monkeypatch, api)
    call = await cloud.send(device, X)
    cloud.report(cloud.t, 17, 24.5, mode="cool")
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.fell_out(LIVING)
    reading, never = asyncio.Event(), asyncio.Event()

    async def stuck(serial, *, once=False, timeout=30):
        if once:
            reading.set()
            await never.wait()
        return await cloud.get(serial, once=once, timeout=timeout)

    monkeypatch.setattr(api, "get_device_details", stuck)
    gate.set()
    await cloud.run(1)
    assert reading.is_set() and LIVING in coordinator._deliveries
    await coordinator.async_shutdown()
    never.set()
    await cloud.run(1)
    assert call.done() and "shutting down" in str(call.exception())
    assert len(cloud.posts) == posts
    assert not any(c.uncertain for c in coordinator.pending.get(LIVING, []))


async def test_the_last_look_does_nothing_for_a_unit_that_came_back(
    coordinator, cloud, monkeypatch, api
):
    """The request waited (a 429, a new token) while the unit left and came back: its
    last look builds nothing for the new unit and leaves its state alone."""
    device = await start(coordinator, cloud)
    gate = gated(cloud, monkeypatch, api)
    call = await cloud.send(device, {"spHeat": 17})
    assert LIVING in coordinator._deliveries
    zones = api.zones
    api.zones = []
    await coordinator._async_update_data()
    api.zones = zones
    await coordinator._async_update_data()
    built, build = [], coordinator._request_for

    def spy(serial, batch):
        built.append(batch)
        return build(serial, batch)

    monkeypatch.setattr(coordinator, "_request_for", spy)
    gate.set()
    await cloud.run(2)
    assert built == [] and cloud.posts == []
    assert call.done() and "removed" in str(call.exception())

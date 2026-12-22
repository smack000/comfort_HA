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
from custom_components.kumo_cloud.api import KumoCloudConnectionError, KumoCloudUncertainError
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
        record = detail(
            updatedAt=datetime.fromtimestamp(self.wall + at, UTC).isoformat(),
            realValues={}, **values,
        )
        for sent_at, commands in self.posts:
            if sent_at > at:
                record.update(commands)
        return record

    async def post(self, serial: str, commands: dict[str, Any]):
        await asyncio.sleep(0)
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

    async def slow(serial, commands):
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


async def test_a_mode_set_in_the_app_ends_the_wait(coordinator, cloud, caplog):
    """Cool at 23 chosen in the app meanwhile: the range that waited stays out."""
    device, _ = await pair(coordinator, cloud)
    cloud.report(30, 17, 23, mode="cool")
    await cloud.run(130)
    assert [commands for _, commands in cloud.posts] == [X]
    assert "no longer in heat_cool" in caplog.text
    assert shown(device) == (17, 23)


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

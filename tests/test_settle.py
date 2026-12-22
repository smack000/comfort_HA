"""The settle check: a heat_cool setpoint command the adapter dropped is sent again.

The coordinator tests replay the live sequences of 2026-12-20
(docs/cloud-behavior.md, docs/evidence/2026-12-20/logs) with the fake cloud.
The check's timer is not waited for: each test runs the check's read itself
(`_settle`) at the moment the timer would fire.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import MagicMock

import aiohttp
import pytest

from custom_components.kumo_cloud import api as api_module
from custom_components.kumo_cloud import settle
from custom_components.kumo_cloud.api import (
    KumoCloudAPI,
    KumoCloudConnectionError,
    KumoCloudUncertainError,
)
from custom_components.kumo_cloud.coordinator import KumoCloudDevice
from custom_components.kumo_cloud.settle import UnitCheck, explicit_setpoints

from .conftest import _REAL_SLEEP, LIVING, detail
from .test_api import FakeResponse, FakeSession, dns_error

# Pairs of setpoints sent seconds apart; the wait between them is test_hold.py's.
pytestmark = pytest.mark.usefixtures("no_hold")


def stamp(second: int) -> str:
    return f"2026-12-20T23:08:{second:02d}.000Z"


def at(second: int) -> datetime:
    return datetime(2026, 12, 20, 23, 8, second, tzinfo=UTC)


def report(sp_heat: float, sp_cool: float, second: int, mode: str = "autoCool") -> dict:
    return detail(
        operationMode=mode, spHeat=sp_heat, spCool=sp_cool, updatedAt=stamp(second)
    )


async def flush() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


async def start(coordinator) -> KumoCloudDevice:
    coordinator.data = await coordinator._async_update_data()
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


async def run_check(coordinator) -> None:
    """What the check's timer starts, run now."""
    check = coordinator._checks[LIVING]
    await coordinator._settle(LIVING, check, check.arm)
    await flush()


def sent(api) -> list[dict]:
    return [commands for _, commands in api.sent]


# ---- UnitCheck ---------------------------------------------------------------


def check_after_pair() -> UnitCheck:
    """brk T4: held 18/24, sent 17/25, then 15.5/26.5."""
    check = UnitCheck(started=0.0)
    check.sent({"spHeat": 17, "spCool": 25}, {"spHeat": 18, "spCool": 24}, at(0))
    check.sent({"spHeat": 15.5, "spCool": 26.5}, {"spHeat": 17, "spCool": 25}, at(1))
    return check


def test_stale_values_are_the_held_and_the_replaced_ones():
    check = check_after_pair()
    assert check.target == {"spHeat": 15.5, "spCool": 26.5}
    assert check.stale == {"spHeat": [18.0, 17.0], "spCool": [24.0, 25.0]}
    assert check.generation == 2


def test_back_on_the_first_command_of_a_pair_is_lost():
    check = check_after_pair()
    verdict = check.judge(report(17, 25, 30), at(30))
    assert verdict.result == settle.LOST
    assert verdict.lost == {"spHeat": 17, "spCool": 25}


def test_back_on_the_held_value_is_lost():
    check = check_after_pair()
    assert check.judge(report(18, 24, 30), at(30)).result == settle.LOST


def test_one_setpoint_back_is_lost():
    """brk T9's report: the new spHeat with the old spCool."""
    check = check_after_pair()
    verdict = check.judge(report(15.5, 25, 30), at(30))
    assert verdict.result == settle.LOST
    assert verdict.lost == {"spCool": 25}


def test_target_shown_is_ok():
    check = check_after_pair()
    assert check.judge(report(15.5, 26.5, 30), at(30)).result == settle.OK


def test_no_report_since_the_send_waits():
    """A record with the updatedAt from before the send is the cloud's echo."""
    check = check_after_pair()
    assert check.judge(report(17, 25, 1), at(1)).result == settle.WAIT
    assert check.judge(report(17, 25, 1), None).result == settle.WAIT


def test_a_third_value_leaves_the_check():
    """The Comfort app set spCool to a value Home Assistant never sent."""
    check = check_after_pair()
    verdict = check.judge(report(15.5, 27.5, 30), at(30))
    assert verdict.result == settle.OK
    assert verdict.foreign == {"spCool": 27.5}
    assert check.target == {"spHeat": 15.5}


def test_both_third_values_end_the_check():
    check = check_after_pair()
    assert check.judge(report(19, 27.5, 30), at(30)).result == settle.END


def test_a_mode_change_ends_the_check():
    check = check_after_pair()
    assert check.judge(report(17, 25, 30, mode="heat"), at(30)).result == settle.END
    off = report(17, 25, 30)
    off["power"] = 0
    assert check.judge(off, at(30)).result == settle.END


def test_a_missing_setpoint_waits():
    check = check_after_pair()
    record = report(15.5, 26.5, 30)
    record["spCool"] = None
    assert check.judge(record, at(30)).result == settle.WAIT


def test_a_value_sent_again_is_not_stale():
    check = check_after_pair()
    check.sent({"spHeat": 17, "spCool": 25}, {}, at(2))
    assert check.target == {"spHeat": 17.0, "spCool": 25.0}
    assert 17.0 not in check.stale["spHeat"] and 15.5 in check.stale["spHeat"]


def test_a_new_user_send_resets_the_resends():
    check = check_after_pair()
    check.resends = 2
    check.sent({"spHeat": 16, "spCool": 26}, {}, at(3))
    assert check.resends == 0


def test_overlay_shows_the_target_over_a_stale_value_only():
    check = check_after_pair()
    stale = report(17, 27.5, 30)
    check.overlay(stale, busy=set())
    assert (stale["spHeat"], stale["spCool"]) == (15.5, 27.5)
    busy = report(17, 25, 30)
    check.overlay(busy, busy={"spHeat"})
    assert (busy["spHeat"], busy["spCool"]) == (17, 26.5)


def test_explicit_setpoints_leave_out_carried_ones():
    commands = {"operationMode": "auto", "spHeat": 20, "spCool": 24}
    assert explicit_setpoints(commands, frozenset({"spHeat"})) == {"spCool": 24}


# ---- the coordinator ---------------------------------------------------------


async def test_dropped_pair_is_sent_again(api, coordinator, fast_sleep):
    """brk T4 (twice, 2026-12-20 16:44 and 17:08): 17/25, then 15.5/26.5 20 s later.

    The second command was reported, then the first one's values came back at
    +66 s and stayed. One resend fixed it.
    """
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(17, 25, 5)
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"spHeat": 15.5, "spCool": 26.5})
    assert LIVING in coordinator._check_timers

    api.details[LIVING] = report(17, 25, 50)  # the stale report, the last one
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 15.5, "spCool": 26.5}
    assert len(api.sent) == 3
    assert coordinator._checks[LIVING].resends == 1
    assert LIVING in coordinator._check_timers  # the resend is checked too

    api.details[LIVING] = report(15.5, 26.5, 59)
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert len(api.sent) == 3


async def test_recovered_command_is_not_sent_again(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(17, 25, 30)
    await run_check(coordinator)
    assert len(api.sent) == 1
    assert LIVING not in coordinator._checks
    assert LIVING not in coordinator._check_timers


async def test_mode_then_setpoints_dropped_is_sent_again(api, coordinator, fast_sleep):
    """The scheduler pattern (brk T5, Austin 2026-12-18 17:30): heat, then
    heat_cool with the unit's setpoints, then new setpoints seconds later; the
    carried setpoints came back at +80 s and stayed."""
    api.details[LIVING] = report(15.5, 26.5, 0, mode="heat")
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5}
    assert LIVING not in coordinator._checks  # no setpoint was asked for
    api.details[LIVING] = report(15.5, 26.5, 5)
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"spHeat": 16.5, "spCool": 25.5})
    api.details[LIVING] = report(15.5, 26.5, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 16.5, "spCool": 25.5}


async def test_carried_setpoints_count_as_stale(api, coordinator, fast_sleep):
    """A mode command carried 20/23.5; another controller then moved the unit;
    a stale report bringing the carried values back is still a lost command."""
    api.details[LIVING] = report(20, 23.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    api.details[LIVING] = report(21, 24, 5)
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"spHeat": 18, "spCool": 24.5})
    assert 20.0 in coordinator._checks[LIVING].stale["spHeat"]
    api.details[LIVING] = report(20, 23.5, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 18, "spCool": 24.5}


async def test_combined_mode_and_setpoints_from_heat(api, coordinator, fast_sleep):
    """probe D2: one heat_cool call from heat; the unit went back to 17/25.

    The setpoints of the unit's last report in auto count as stale too (the
    adapter brought back ten-minute-old ones after cool mode, kp restore).
    """
    api.details[LIVING] = report(19, 23, 0, mode="autoHeat")
    device = await start(coordinator)
    api.details[LIVING] = report(17, 25, 2, mode="heat")
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"operationMode": "auto", "spHeat": 18, "spCool": 24})
    check = coordinator._checks[LIVING]
    assert check.stale == {"spHeat": [17.0, 19.0], "spCool": [25.0, 23.0]}
    api.details[LIVING] = report(17, 25, 50, mode="autoHeat")
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 18, "spCool": 24}


async def test_change_made_elsewhere_is_left_alone(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(16, 27, 30)  # the Comfort app
    await run_check(coordinator)
    assert len(api.sent) == 1
    assert LIVING not in coordinator._checks


async def test_resends_stop_at_the_limit(api, coordinator, fast_sleep, caplog):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    for second in (30, 40, 50):
        api.details[LIVING] = report(18, 24, second)
        await run_check(coordinator)
    assert len(api.sent) == 1 + settle.MAX_RESENDS
    assert LIVING not in coordinator._checks
    assert "after 2 resends" in caplog.text


async def test_no_report_since_the_send_tries_again_then_ends(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    for _ in range(settle.MAX_RETRIES):
        await run_check(coordinator)
        assert LIVING in coordinator._check_timers
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert len(api.sent) == 1


async def test_failed_read_tries_again(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = KumoCloudConnectionError("boom")
    await run_check(coordinator)
    assert coordinator._checks[LIVING].retries == 1
    api.details[LIVING] = report(18, 24, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 17, "spCool": 25}


async def test_no_check_outside_heat_cool(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0, mode="cool")
    device = await start(coordinator)
    await device.send_command({"spCool": 25})
    assert LIVING not in coordinator._checks


async def test_mode_change_away_from_heat_cool_replaces_the_check(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    before = coordinator._checks[LIVING]
    await device.send_command({"operationMode": "cool"})
    assert coordinator._checks[LIVING] is not before
    assert coordinator._checks[LIVING].mode == "cool"


async def test_busy_unit_is_checked_later(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.send_gate = asyncio.Event()
    user = asyncio.create_task(device.send_command({"fanSpeed": "quiet"}))
    await flush()
    api.details[LIVING] = report(18, 24, 50)
    await run_check(coordinator)
    assert len(api.sent) == 1  # nothing resent while a command is out
    assert LIVING in coordinator._check_timers
    api.send_gate.set()
    await user


async def test_users_newer_command_supersedes_a_queued_repair(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    check = coordinator._checks[LIVING]
    api.send_gate = asyncio.Event()
    fan = asyncio.create_task(device.send_command({"fanSpeed": "quiet"}))
    await flush()
    repair = asyncio.create_task(
        coordinator.async_send(
            LIVING, dict(check.target), repair=(check, check.generation)
        )
    )
    user = asyncio.create_task(device.send_command({"spHeat": 19, "spCool": 23}))
    await flush()
    api.send_gate.set()
    await fan
    await user
    with pytest.raises(Exception, match="superseded"):
        await repair
    assert sent(api)[-1] == {"spHeat": 19, "spCool": 23}
    assert {"spHeat": 17, "spCool": 25} not in sent(api)[1:]


async def test_mode_command_carries_the_target_not_a_stale_report(
    api, coordinator, fast_sleep
):
    """A stale report must not be copied into the next command's setpoints."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(17, 25, 5)
    await coordinator.async_refresh_device(LIVING)  # shown: the command clears
    api.details[LIVING] = report(18, 24, 40)  # stale
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["spHeat"] == 18  # what the cloud reports is shown
    assert device.accepted_data["spHeat"] == 17
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17, "spCool": 25}


async def test_cut_off_request_ends_the_check(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    with pytest.raises(Exception, match="cut off"):
        await device.send_command({"spHeat": 16, "spCool": 26})
    assert LIVING not in coordinator._checks
    assert len(api.sent) == 2


async def test_shutdown_cancels_the_check(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    await coordinator.async_shutdown()
    assert coordinator._checks == {} and coordinator._check_timers == {}


async def test_check_locks_its_keys_for_the_reconnect_guard(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(17, 25, 5)
    await coordinator.async_refresh_device(LIVING)
    api.details[LIVING] = report(18, 24, 40)  # stale
    await coordinator.async_refresh_device(LIVING)
    known = coordinator._guards[LIVING].known
    assert (known["spHeat"], known["spCool"]) == (17, 25)


# ---- api: a command is never posted twice --------------------------------------


def make_api(monkeypatch, session: FakeSession) -> KumoCloudAPI:
    monkeypatch.setattr(api_module, "async_get_clientsession", lambda hass: session)
    client = KumoCloudAPI(MagicMock())
    client.access_token = "access"
    client.refresh_token = "refresh-0"
    return client


async def test_command_timeout_is_not_posted_again(monkeypatch, fast_sleep):
    session = FakeSession(TimeoutError(), FakeResponse(200))
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudUncertainError):
        await client.send_command(LIVING, {"spHeat": 20})
    assert len(session.requests) == 1


async def test_command_dropped_connection_is_uncertain(monkeypatch):
    session = FakeSession(aiohttp.ServerDisconnectedError())
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudUncertainError):
        await client.send_command(LIVING, {"spHeat": 20})


async def test_command_connect_failure_is_a_plain_refusal(monkeypatch):
    session = FakeSession(dns_error())
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudConnectionError) as raised:
        await client.send_command(LIVING, {"spHeat": 20})
    assert not isinstance(raised.value, KumoCloudUncertainError)


async def test_command_rate_limit_is_still_retried(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(429), FakeResponse(200, {"devices": [LIVING]}))
    client = make_api(monkeypatch, session)
    assert await client.send_command(LIVING, {"spHeat": 20}) == {"devices": [LIVING]}
    assert len(session.requests) == 2


async def test_read_timeout_is_still_retried(monkeypatch, fast_sleep):
    session = FakeSession(TimeoutError(), FakeResponse(200, {"spHeat": 20}))
    client = make_api(monkeypatch, session)
    assert await client.get_device_details(LIVING) == {"spHeat": 20}
    assert len(session.requests) == 2


# ---- review findings -----------------------------------------------------------


def test_a_key_joining_later_gets_its_held_value():
    check = UnitCheck(started=0.0)
    check.sent({"spHeat": 17}, {"spHeat": 18, "spCool": 24}, at(0))
    check.sent({"spCool": 25}, {"spHeat": 17, "spCool": 24.5}, at(1))
    assert check.stale["spCool"] == [24.5]


def test_the_cap_keeps_the_held_value():
    check = UnitCheck(started=0.0)
    check.sent({"spHeat": 10}, {"spHeat": 30}, at(0))
    for value in range(11, 20):
        check.sent({"spHeat": value}, {}, at(1))
    assert check.stale["spHeat"][0] == 30.0
    assert len(check.stale["spHeat"]) == settle.MAX_STALE


def test_a_command_echo_is_not_an_auto_report():
    assert settle.auto_setpoints(detail(operationMode="auto")) is None
    assert settle.auto_setpoints(detail(operationMode="autoHeat")) == {
        "spHeat": 20, "spCool": 23.5
    }


def test_overlay_only_in_heat_cool():
    check = check_after_pair()
    record = report(17, 25, 30, mode="heat")
    check.overlay(record, busy=set())
    assert record["spHeat"] == 17


async def test_repair_leaves_a_key_set_elsewhere_alone(api, coordinator, fast_sleep):
    """spHeat back on the old value, spCool set in the app: only spHeat goes out.
    With the app's spCool as just read, a change made there since is undone."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(18, 27, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 17}


async def test_repair_dropped_for_a_reconnect_watch_is_judged_again(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    check = coordinator._checks[LIVING]
    coordinator._guards[LIVING].watch = object()  # a reconnect being watched
    await coordinator._repair(LIVING, {"spHeat": 17}, (check, check.generation))
    coordinator._guards[LIVING].watch = None
    assert len(api.sent) == 1
    assert coordinator._checks.get(LIVING) is check
    assert LIVING in coordinator._check_timers
    assert check.resends == 0  # nothing went out


async def test_reconnect_watch_makes_the_unit_busy(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    coordinator._guards[LIVING].watch = object()
    api.details[LIVING] = report(18, 24, 50)
    await run_check(coordinator)
    coordinator._guards[LIVING].watch = None
    assert len(api.sent) == 1
    assert LIVING in coordinator._check_timers


async def test_refused_repair_ends_the_check(api, coordinator, fast_sleep, caplog):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]
    api.details[LIVING] = report(18, 24, 50)
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert "its command again" in caplog.text


async def test_a_read_from_before_a_newer_send_is_not_judged(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    check = coordinator._checks[LIVING]
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    api.details[LIVING] = report(18, 24, 50)
    read = asyncio.create_task(coordinator._settle(LIVING, check, check.arm))
    await flush()
    api.detail_gates.append(asyncio.Event())  # the fan command's read-back waits too
    fan = asyncio.create_task(device.send_command({"fanSpeed": "quiet"}))
    await flush()
    gate.set()
    await read
    await flush()
    for held in api.held_gates:
        held.set()
    await fan
    await flush()
    assert len(api.sent) == 2  # the fan command only, no repair
    assert check.retries == 0


async def test_unusable_read_is_tried_again(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = {}
    await run_check(coordinator)
    assert coordinator._checks[LIVING].retries == 1


async def test_unit_removed_drops_its_check(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.zones = []
    await coordinator._async_update_data()
    assert LIVING not in coordinator._checks
    assert LIVING not in coordinator._check_timers


async def test_a_late_command_in_a_long_check_is_still_checked(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    coordinator._checks[LIVING].started -= settle.DEADLINE  # it has run a long time
    await device.send_command({"spHeat": 16, "spCool": 26})
    assert LIVING in coordinator._check_timers


async def test_the_timer_runs_the_check(api, coordinator, fast_sleep, monkeypatch):
    monkeypatch.setattr(settle, "CHECK_DELAY", 0.05)
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(18, 24, 50)
    await _REAL_SLEEP(0.3)
    await flush()
    assert sent(api)[-1] == {"spHeat": 17, "spCool": 25}
    assert len(api.sent) == 2


async def test_no_rate_limit_retry_after_shutdown(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(429), FakeResponse(200))
    client = make_api(monkeypatch, session)
    client.closed = True
    with pytest.raises(KumoCloudConnectionError, match="Shut down"):
        await client.send_command(LIVING, {"spHeat": 20})
    assert len(session.requests) == 1


async def test_superseded_repair_keeps_the_full_wait(api, coordinator, fast_sleep):
    """A repair dropped for a caller's command in the same batch: that command
    armed the full wait, which the repair must not shorten."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    check = coordinator._checks[LIVING]
    api.send_gate = asyncio.Event()
    fan = asyncio.create_task(device.send_command({"fanSpeed": "quiet"}))
    await flush()
    repair = asyncio.create_task(
        coordinator._repair(LIVING, {"spHeat": 17, "spCool": 25}, (check, check.generation))
    )
    mode = asyncio.create_task(
        device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    )
    await flush()
    arms = []
    real_arm = coordinator._arm_check
    coordinator._arm_check = lambda serial, delay: (arms.append(delay), real_arm(serial, delay))
    api.send_gate.set()
    await fan
    await mode
    await repair
    assert settle.BUSY_DELAY not in arms
    assert arms[-1] == settle.CHECK_DELAY


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_command_server_error_may_have_arrived(monkeypatch, fast_sleep, status):
    session = FakeSession(FakeResponse(status), FakeResponse(200))
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudUncertainError, match=str(status)):
        await client.send_command(LIVING, {"spHeat": 20})
    assert len(session.requests) == 1


async def test_read_server_error_is_a_plain_failure(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(500))
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudConnectionError) as raised:
        await client.get_device_details(LIVING)
    assert not isinstance(raised.value, KumoCloudUncertainError)


async def test_command_rate_limit_waits_seconds_not_minutes(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(429), FakeResponse(429), FakeResponse(200))
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudConnectionError, match="429") as raised:
        await client.send_command(LIVING, {"spHeat": 20})
    assert not isinstance(raised.value, KumoCloudUncertainError)
    assert len(session.requests) == 2
    assert fast_sleep == [api_module.COMMAND_RATE_LIMIT_DELAY]


async def test_read_rate_limit_keeps_the_long_backoff(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(429), FakeResponse(429), FakeResponse(200, {"a": 1}))
    client = make_api(monkeypatch, session)
    assert await client.get_device_details(LIVING) == {"a": 1}
    assert fast_sleep == [60, 120]


async def test_server_error_on_a_command_is_shown_as_cut_off(api, coordinator, fast_sleep):
    """Through the coordinator: the caller is told it may have arrived, the
    command stays shown, and nothing is sent again."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    api.send_results = [KumoCloudUncertainError("HTTP error: 502")]
    with pytest.raises(Exception, match="cut off"):
        await device.send_command({"spHeat": 17, "spCool": 25})
    assert len(api.sent) == 1
    assert device.device_data["spHeat"] == 17


# ---- the hold test's findings (docs/evidence/2026-12-21) ---------------------


def test_a_commands_echo_is_not_an_answer():
    check = check_after_pair()
    echo = report(15.5, 26.5, 30, mode="auto")
    assert check.judge(echo, at(30)).result == settle.WAIT
    pending = {**report(15.5, 26.5, 30), "realValues": {"spCool": 25}}
    assert check.judge(pending, at(30)).result == settle.WAIT
    other = {**report(15.5, 26.5, 30), "realValues": {"fanSpeed": "low"}}
    assert check.judge(other, at(30)).result == settle.OK


async def test_return_from_cool_that_ends_on_cools_setpoints(api, coordinator, fast_sleep):
    """Primary Bedroom, 10 of 39: cool 17/25, one call to heat_cool 15.5/26.5, and
    the unit ends in heat_cool on 17/25."""
    api.details[LIVING] = report(17, 25, 0, mode="cool")
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5})
    api.details[LIVING] = report(17, 25, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 15.5, "spCool": 26.5}


@pytest.mark.parametrize("in_between", [False, True])
async def test_setpoints_sent_in_cool_are_known_after_the_return(
    api, coordinator, fast_sleep, in_between
):
    """No read ever showed cool's 17/25, so only what was sent says they are old;
    also when the mode and the setpoints come back in two calls."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool", "spHeat": 17, "spCool": 25})
    coordinator.pending[LIVING].clear()  # its window ended, five minutes later
    coordinator.devices[LIVING] = report(18, 24, 1, mode="cool")
    if in_between:
        await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
        await device.send_command({"spHeat": 15.5, "spCool": 26.5})
    else:
        await device.send_command(
            {"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5}
        )
    assert 17.0 in coordinator._checks[LIVING].stale["spHeat"]
    assert 25.0 in coordinator._checks[LIVING].stale["spCool"]
    assert LIVING not in coordinator._other_mode


async def test_setpoints_from_another_mode_count_for_the_return_only(
    api, coordinator, fast_sleep
):
    """Later in heat_cool, someone choosing cool's old 25 is not a lost command."""
    api.details[LIVING] = report(18, 24, 0, mode="cool")
    device = await start(coordinator)
    await device.send_command({"spCool": 25})
    await device.send_command({"operationMode": "auto", "spHeat": 18, "spCool": 24.5})
    coordinator._end_check(LIVING, None)
    api.details[LIVING] = report(18, 24.5, 5)
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"spHeat": 16, "spCool": 26})
    assert 25.0 not in coordinator._checks[LIVING].stale["spCool"]


async def test_cools_setpoints_outlast_a_second_mode_command(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool", "spHeat": 17, "spCool": 25})
    coordinator.pending[LIVING].clear()
    coordinator.devices[LIVING] = report(18, 24, 1, mode="cool")
    for _ in range(2):
        await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await device.send_command({"spHeat": 15.5, "spCool": 26.5})
    assert 17.0 in coordinator._checks[LIVING].stale["spHeat"]


# ---- a mode command close behind a heat_cool one ------------------------------


async def off_behind_a_pair(api, coordinator) -> KumoCloudDevice:
    """Austin 2026-12-21, second_floor off_in_hold: 17.5/24, then off with the
    16.5/25 that was waiting, 25 s later."""
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    api.details[LIVING] = report(17.5, 24, 5)
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"operationMode": "off", "spHeat": 16.5, "spCool": 25})
    return device


def off(sp_heat: float, sp_cool: float, second: int) -> dict:
    return {**report(sp_heat, sp_cool, second, mode="off"), "power": 0}


async def test_a_unit_back_on_after_off_is_turned_off_again(
    api, coordinator, fast_sleep, caplog
):
    await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = report(17.5, 24, 50, mode="cool")
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "off", "spHeat": 16.5, "spCool": 25}
    assert len(api.sent) == 3
    assert "dropped a command" in caplog.text
    # Once: whoever turns it on from here on means it.
    assert LIVING not in coordinator._checks
    assert not coordinator.meant_off(LIVING)


async def test_an_off_that_held_is_left_alone(api, coordinator, fast_sleep):
    await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = off(16.5, 25, 50)
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert len(api.sent) == 2


async def test_an_off_unit_back_on_old_setpoints_gets_the_new_ones(
    api, coordinator, fast_sleep
):
    await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = off(17.5, 24, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "off", "spHeat": 16.5, "spCool": 25}


@pytest.mark.parametrize(
    "record",
    [
        report(17.5, 23, 50, mode="cool"),  # other setpoints: set at the unit or in the app
        report(17.5, 24, 50, mode="dry"),
    ],
)
async def test_a_unit_turned_on_elsewhere_stays_on(api, coordinator, fast_sleep, record):
    await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = record
    await run_check(coordinator)
    assert len(api.sent) == 2
    assert LIVING not in coordinator._checks


async def test_a_mode_undone_into_heat_cool_is_set_again(api, coordinator, fast_sleep):
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    api.details[LIVING] = report(17.5, 24, 50, mode="autoCool")
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "cool", "spHeat": 17.5, "spCool": 24}


async def test_a_mode_long_after_a_heat_cool_command_is_not_checked(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    coordinator._holds[LIVING].sent -= 121
    await device.send_command({"operationMode": "off"})
    assert LIVING not in coordinator._checks


async def test_heat_cool_again_ends_the_off_check(api, coordinator, fast_sleep):
    device = await off_behind_a_pair(api, coordinator)
    await device.send_command({"operationMode": "auto", "spHeat": 16, "spCool": 26})
    check = coordinator._checks[LIVING]
    assert check.mode is None
    assert check.target == {"spHeat": 16, "spCool": 26}
    assert not coordinator.meant_off(LIVING)


async def test_turned_on_again_gets_the_setpoints_sent_with_off(
    api, coordinator, fast_sleep
):
    """The unit went back to 17.5/24 while off; the 16.5/25 was asked for last."""
    device = await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = off(17.5, 24, 15)
    coordinator.pending[LIVING].clear()
    await coordinator.async_refresh_device(LIVING)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}


async def test_a_second_mode_command_is_checked_too(api, coordinator, fast_sleep):
    device = await off_behind_a_pair(api, coordinator)
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    await device.send_command({"operationMode": "off"})
    check = coordinator._checks[LIVING]
    assert check.mode == "off"
    assert 17.5 in check.stale["spHeat"]


async def test_a_temperature_set_in_the_checked_mode_joins_the_check(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    await device.send_command({"spCool": 25})
    assert coordinator._checks[LIVING].mode == "cool"
    api.details[LIVING] = report(17.5, 24, 50, mode="autoCool")
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "cool", "spHeat": 17.5, "spCool": 25}


async def test_a_heat_command_undone_into_cool_is_set_again(api, coordinator, fast_sleep):
    """The late command shows as the stage the unit had, whatever mode came after."""
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await device.send_command({"operationMode": "heat"}, preserve=("spHeat", "spCool"))
    api.details[LIVING] = report(17.5, 24, 50, mode="cool")
    await run_check(coordinator)
    assert sent(api)[-1]["operationMode"] == "heat"


@pytest.mark.parametrize("mode", ["cool", "autoCool"])
async def test_setpoints_alone_do_not_cancel_an_undone_off(
    api, coordinator, fast_sleep, mode
):
    device = await off_behind_a_pair(api, coordinator)
    api.details[LIVING] = report(17.5, 24, 40, mode=mode)
    coordinator.pending[LIVING].clear()
    await coordinator.async_refresh_device(LIVING)
    before = coordinator._checks[LIVING].late_until
    await device.send_command({"spCool": 23})
    check = coordinator._checks[LIVING]
    assert check.mode == "off"
    # In heat_cool the new setpoint can come late too.
    assert (check.late_until > before) == (mode == "autoCool")
    api.details[LIVING] = report(17.5, 23, 50, mode=mode)
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "off", "spHeat": 16.5, "spCool": 23}


async def test_a_fan_command_does_not_put_the_off_check_back(
    api, coordinator, fast_sleep, monkeypatch
):
    delays = []
    arm = coordinator._arm_check
    monkeypatch.setattr(
        coordinator, "_arm_check", lambda s, d: (delays.append(d), arm(s, d))
    )
    device = await off_behind_a_pair(api, coordinator)
    await device.send_command({"fanSpeed": "quiet"})
    assert delays[-2:] == [pytest.approx(125, abs=1)] * 2


async def test_turned_on_again_the_setpoints_are_checked(api, coordinator, fast_sleep):
    """17.5/24 may still come late, after the turn_on too."""
    device = await off_behind_a_pair(api, coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert coordinator._checks[LIVING].mode is None
    api.details[LIVING] = report(17.5, 24, 50)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 16.5, "spCool": 25}


async def test_an_undone_off_is_not_what_a_reconnect_puts_back(
    api, coordinator, fast_sleep
):
    await off_behind_a_pair(api, coordinator)
    coordinator.pending[LIVING].clear()
    api.details[LIVING] = report(17.5, 24, 40, mode="cool")
    await coordinator.async_refresh_device(LIVING)
    assert coordinator._guards[LIVING].known["mode"] == "off"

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
from custom_components.kumo_cloud import coordinator as coordinator_module
from custom_components.kumo_cloud import settle
from custom_components.kumo_cloud.api import (
    KumoCloudAPI,
    KumoCloudConnectionError,
    KumoCloudRefusedError,
    KumoCloudUncertainError,
)
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import KumoCloudDevice
from custom_components.kumo_cloud.settle import UnitCheck, explicit_setpoints

from .conftest import _REAL_SLEEP, LIVING, PROFILE, detail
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


@pytest.fixture(autouse=True)
def no_cloud_clock(api):
    """The records here are dated 2026-12-20: not to be compared with the time now."""
    api.clock_offset = None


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
    assert coordinator._checks[LIVING].back  # the mode, and the setpoints with it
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


async def test_resends_stop_at_the_limit_with_a_command_waiting(
    api, coordinator, fast_sleep, caplog
):
    """A fan change queued during the last read: the check still ends on that read
    and the unit's own setpoints show, without waiting for the fan change."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    for second in (30, 40):
        api.details[LIVING] = report(18, 24, second)
        await run_check(coordinator)
    assert len(api.sent) == 1 + settle.MAX_RESENDS
    check = coordinator._checks[LIVING]
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    api.details[LIVING] = report(18, 24, 50)
    read = asyncio.create_task(coordinator._settle(LIVING, check, check.arm))
    await flush()
    api.send_gate = asyncio.Event()
    fan = asyncio.create_task(device.send_command({"fanSpeed": "quiet"}))
    await flush()
    gate.set()
    await read
    await flush()
    try:
        assert LIVING not in coordinator._checks
        assert "after 2 resends" in caplog.text
        shown = coordinator.device_state(LIVING)
        assert (shown["spHeat"], shown["spCool"]) == (18, 24)
    finally:
        api.send_gate.set()
        for held in api.held_gates:
            held.set()
        await fan
        await flush()
    assert sent(api)[-1] == {"fanSpeed": "quiet"}
    assert len(api.sent) == 2 + settle.MAX_RESENDS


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
    assert coordinator.devices[LIVING]["spHeat"] == 18
    assert device.device_data["spHeat"] == 17  # what was sent stays shown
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


async def wanted() -> bool:
    """send_command's last look before the POST: always yes here."""
    return True


async def test_command_timeout_is_not_posted_again(monkeypatch, fast_sleep):
    session = FakeSession(TimeoutError(), FakeResponse(200))
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudUncertainError):
        await client.send_command(LIVING, {"spHeat": 20}, wanted)
    assert len(session.requests) == 1


async def test_command_dropped_connection_is_uncertain(monkeypatch):
    session = FakeSession(aiohttp.ServerDisconnectedError())
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudUncertainError):
        await client.send_command(LIVING, {"spHeat": 20}, wanted)


async def test_command_connect_failure_is_a_plain_refusal(monkeypatch):
    session = FakeSession(dns_error())
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudConnectionError) as raised:
        await client.send_command(LIVING, {"spHeat": 20}, wanted)
    assert not isinstance(raised.value, KumoCloudUncertainError)


async def test_a_refused_request_is_told_apart(monkeypatch):
    for status, refused in ((400, True), (404, False)):
        client = make_api(monkeypatch, FakeSession(FakeResponse(status)))
        with pytest.raises(KumoCloudConnectionError) as raised:
            await client.send_command(LIVING, {"spHeat": 20}, wanted)
        assert isinstance(raised.value, KumoCloudRefusedError) is refused


async def test_command_rate_limit_is_still_retried(monkeypatch, fast_sleep):
    session = FakeSession(FakeResponse(429), FakeResponse(200, {"devices": [LIVING]}))
    client = make_api(monkeypatch, session)
    assert await client.send_command(LIVING, {"spHeat": 20}, wanted) == {"devices": [LIVING]}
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
        await client.send_command(LIVING, {"spHeat": 20}, wanted)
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
    coordinator._arm_check = lambda serial, delay, **kw: (
        arms.append(delay), real_arm(serial, delay, **kw)
    )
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
        await client.send_command(LIVING, {"spHeat": 20}, wanted)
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
        await client.send_command(LIVING, {"spHeat": 20}, wanted)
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


async def test_a_mode_long_after_a_heat_cool_command_is_checked_for_a_drop_only(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    coordinator._holds[LIVING].sent -= 121
    await device.send_command({"operationMode": "off"})
    assert coordinator._checks[LIVING].copy_only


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
        coordinator, "_arm_check", lambda s, d, **kw: (delays.append(d), arm(s, d, **kw))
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


# ---- what is shown: the command, until it has failed ----------------------------


def shown(device) -> tuple:
    """Mode and setpoints as the climate entity reads them."""
    data = device.device_data
    return settle.commanded_mode(data), data["spHeat"], data["spCool"]


async def seen(api, coordinator, record: dict) -> None:
    """The unit reports this, and Home Assistant reads it."""
    api.details[LIVING] = record
    await coordinator.async_refresh_device(LIVING)


async def one_change(api, coordinator, before=(18, 24), to=(17, 25)) -> KumoCloudDevice:
    """A change in heat_cool that the unit has reported once."""
    api.details[LIVING] = report(*before, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": to[0], "spCool": to[1]})
    await seen(api, coordinator, report(*to, 5))
    assert not coordinator.pending.get(LIVING)
    return device


async def test_a_change_never_jumps_back_while_it_is_checked(api, coordinator, fast_sleep):
    """Old setpoints back, one key at a time as seen live, then a resend that holds:
    every state an entity could have written shows what was asked for."""
    device = await one_change(api, coordinator)
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    for record in (report(18, 25, 40), report(18, 24, 45), report(18, 24, 50)):
        await seen(api, coordinator, record)
    await run_check(coordinator)  # still old: sent again
    assert len(api.sent) == 2
    await seen(api, coordinator, report(17, 25, 55))
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert states and set(states) == {("auto", 17, 25)}


async def test_the_old_value_shows_once_the_retries_have_failed(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    for second in (30, 40):
        await seen(api, coordinator, report(18, 24, second))
        await run_check(coordinator)
        # The resend is reported, then undone like the first one.
        await seen(api, coordinator, report(17, 25, second + 5))
    assert len(api.sent) == 1 + settle.MAX_RESENDS
    await seen(api, coordinator, report(18, 24, 50))
    assert shown(device) == ("auto", 17, 25)
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert shown(device) == ("auto", 18, 24)
    # The entities were told, not left to the next poll.
    assert states[-1] == ("auto", 18, 24)
    assert set(states[:-1]) == {("auto", 17, 25)}


async def test_an_unreported_resend_does_not_hide_the_failure(api, coordinator, fast_sleep):
    """The cloud takes every resend and the unit reports none: they are still pending
    when the check gives up, and must not stay shown to the end of their window."""
    device = await one_change(api, coordinator)
    states: list[tuple] = []
    for second in (30, 40, 50):
        await seen(api, coordinator, report(18, 24, second))
        coordinator.async_add_listener(lambda: states.append(shown(device)))
        await run_check(coordinator)
    assert LIVING not in coordinator._checks and LIVING not in coordinator.pending
    assert states[-1] == shown(device) == ("auto", 18, 24)


async def test_a_mode_change_shows_the_setpoints_that_were_shown(
    api, coordinator, fast_sleep
):
    """Cool at 23 undone into heat_cool at 24, then heat_cool asked for: 24 never shows."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await seen(api, coordinator, report(17.5, 24, 5))
    await device.send_command({"operationMode": "cool", "spCool": 23})
    await seen(api, coordinator, report(17.5, 23, 10, mode="cool"))
    await seen(api, coordinator, report(17.5, 24, 40))
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17.5, "spCool": 23}
    await seen(api, coordinator, report(17.5, 24, 45))
    assert set(states) == {("auto", 17.5, 23)}


async def test_the_check_decides_for_the_keys_it_follows(api, coordinator, fast_sleep):
    """19 was set in the app before the last change. When it comes back and stays, the
    unit lost that change (Austin 2026-12-22, 2 of 3 times): covered, and sent again."""
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(19, 25, 20))
    assert shown(device) == ("auto", 19, 25)
    await device.send_command({"spHeat": 16})
    await seen(api, coordinator, report(16, 25, 30))
    await seen(api, coordinator, report(19, 25, 40))
    assert shown(device) == ("auto", 16, 25)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 16, "spCool": 25}
    assert shown(device) == ("auto", 16, 25)


async def test_calls_follow_the_mode_that_is_shown(api, coordinator, fast_sleep):
    """Turned off here and undone: turn_on goes back to heat_cool, not to the stage the
    unit came back in."""
    device = await off_behind_a_pair(api, coordinator)
    await seen(api, coordinator, off(16.5, 25, 20))
    await seen(api, coordinator, report(17.5, 24, 40, mode="cool"))
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    assert entity.hvac_mode == "off"
    await entity.async_turn_on()
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}


async def test_the_old_value_shows_when_the_resend_is_refused(api, coordinator, fast_sleep):
    device = await one_change(api, coordinator)
    states: list[tuple] = []
    await seen(api, coordinator, report(18, 24, 40))
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    api.send_results = [KumoCloudConnectionError("refused")]
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert states[-1] == shown(device) == ("auto", 18, 24)


async def test_the_old_value_shows_when_the_check_gets_no_answer(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(18, 24, 40))
    api.details[LIVING] = {}
    for _ in range(settle.MAX_RETRIES + 1):
        assert shown(device) == ("auto", 17, 25)
        await run_check(coordinator)
    assert LIVING not in coordinator._checks
    assert shown(device) == ("auto", 18, 24)


async def test_a_change_made_elsewhere_shows_at_once(api, coordinator, fast_sleep):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(17, 23, 40))  # spCool set in the app
    assert shown(device) == ("auto", 17, 23)
    await seen(api, coordinator, report(18, 23, 45))  # and spHeat back on the old one
    assert shown(device) == ("auto", 17, 23)
    await seen(api, coordinator, report(18, 24, 50, mode="cool"))
    assert shown(device) == ("cool", 18, 24)


async def test_a_newer_command_shows_over_the_checked_one(api, coordinator, fast_sleep):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(18, 24, 40))
    # Back to the old value on purpose: it is not taken for the late report.
    task = asyncio.ensure_future(device.send_command({"spHeat": 18}))
    await flush()
    assert shown(device) == ("auto", 18, 25)
    await task
    assert shown(device) == ("auto", 18, 25)


async def test_an_undone_off_stays_shown_as_off(api, coordinator, fast_sleep):
    device = await off_behind_a_pair(api, coordinator)
    await seen(api, coordinator, off(16.5, 25, 20))
    assert not coordinator.pending.get(LIVING)
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    await seen(api, coordinator, report(17.5, 24, 40, mode="cool"))
    assert device.device_data["power"] == 0
    await run_check(coordinator)
    assert sent(api)[-1]["operationMode"] == "off"
    assert {mode for mode, *_ in states} == {"off"}
    # Sent again once; what the unit does after that is what is shown.
    await seen(api, coordinator, off(16.5, 25, 50))
    await seen(api, coordinator, report(17.5, 24, 55, mode="cool"))
    assert device.device_data["operationMode"] == "cool"


async def test_an_undone_off_shows_when_the_resend_is_refused(api, coordinator, fast_sleep):
    device = await off_behind_a_pair(api, coordinator)
    await seen(api, coordinator, off(16.5, 25, 20))
    await seen(api, coordinator, report(17.5, 24, 40, mode="cool"))
    api.send_results = [KumoCloudConnectionError("refused")]
    await run_check(coordinator)
    assert shown(device) == ("cool", 17.5, 24)


@pytest.mark.parametrize(
    "record", [report(17.5, 23, 50, mode="cool"), report(17.5, 24, 50, mode="dry")]
)
async def test_a_unit_turned_on_elsewhere_is_shown_on(api, coordinator, fast_sleep, record):
    device = await off_behind_a_pair(api, coordinator)
    await seen(api, coordinator, off(16.5, 25, 20))
    await seen(api, coordinator, record)
    assert shown(device) == (record["operationMode"], record["spHeat"], record["spCool"])


async def test_a_mode_undone_into_heat_cool_stays_shown(api, coordinator, fast_sleep):
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await seen(api, coordinator, report(17.5, 24, 5))
    await device.send_command({"operationMode": "cool", "spCool": 23})
    await seen(api, coordinator, report(17.5, 23, 10, mode="cool"))
    await seen(api, coordinator, report(17.5, 24, 40))
    assert shown(device) == ("cool", 17.5, 23)


async def test_a_bare_return_to_heat_cool_does_not_show_older_setpoints(
    api, coordinator, fast_sleep
):
    """The check that follows it knows what a late report can bring back."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await seen(api, coordinator, report(16, 25, 5, mode="cool"))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(16, 25, 10))
    await seen(api, coordinator, report(18, 24, 40))
    assert shown(device) == ("auto", 16, 25)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 16, "spCool": 25}
    assert shown(device) == ("auto", 16, 25)


async def test_ending_a_check_with_nothing_covered_tells_nobody(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    calls: list[int] = []
    coordinator.async_add_listener(lambda: calls.append(1))
    coordinator._end_check(LIVING, "test")
    assert not calls
    assert shown(device) == ("auto", 17, 25)


# ---- the cloud's own copy of a command is not the unit's answer -------------------


async def test_a_report_from_before_the_command_does_not_flip_it(
    api, coordinator, fast_sleep
):
    """Off, then on again (Austin 2026-12-21, off_on_fast): the read 1 s after the send
    showed the command, the report right after it still the state before, for 5 s."""
    api.details[LIVING] = off(17, 25, 0)
    device = await start(coordinator)
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    api.details[LIVING] = report(17, 25, 0, mode="auto")  # the cloud's copy
    await device.send_command({"operationMode": "auto", "spHeat": 17, "spCool": 25})
    assert "operationMode" in coordinator._echoes[LIVING]
    await seen(api, coordinator, off(17, 25, 2))
    await seen(api, coordinator, report(17, 25, 7))
    assert not coordinator._echoes.get(LIVING)
    assert set(states) == {("auto", 17, 25)}


@pytest.mark.parametrize(
    ("command", "key"), [({"fanSpeed": "quiet"}, "fanSpeed"), ({"spHeat": 18}, "spHeat")]
)
async def test_every_kind_of_change_waits_for_a_report(
    api, coordinator, fast_sleep, command, key
):
    before = report(17, 25, 0, mode="heat")
    api.details[LIVING] = before
    device = await start(coordinator)
    api.details[LIVING] = {**before, **command}
    await device.send_command(command)
    await seen(api, coordinator, {**before, "updatedAt": stamp(2)})
    assert device.device_data[key] == command[key]
    await seen(api, coordinator, {**before, **command, "updatedAt": stamp(6)})
    assert not coordinator._echoes.get(LIVING)
    # From here on it is the unit's: a change made elsewhere shows at once.
    await seen(api, coordinator, {**before, "updatedAt": stamp(20)})
    assert device.device_data[key] == before[key]


async def test_a_value_the_unit_has_not_taken_is_an_echo(api, coordinator, fast_sleep):
    before = report(17, 25, 0, mode="heat")
    api.details[LIVING] = before
    device = await start(coordinator)
    api.details[LIVING] = {
        **before, "spHeat": 18, "updatedAt": stamp(2), "realValues": {"spHeat": 17}
    }
    await device.send_command({"spHeat": 18})
    assert "spHeat" in coordinator._echoes[LIVING]
    await seen(api, coordinator, {**before, "spHeat": 18, "updatedAt": stamp(5), "realValues": {}})
    assert not coordinator._echoes.get(LIVING)


async def test_an_echo_without_a_report_ends_soon(
    api, coordinator, fast_sleep, monkeypatch
):
    """A command that changes nothing gets no report: it must not hide a change made
    elsewhere for the whole window. One read first: the report could be an old one."""
    monkeypatch.setattr(coordinator_module, "ECHO_FOR", 0.2)
    before = report(17, 25, 0, mode="heat")
    api.details[LIVING] = before
    device = await start(coordinator)
    await device.send_command({"spHeat": 17})
    assert LIVING not in coordinator.pending  # nothing sent or decided uses it
    assert device.accepted_data["spHeat"] == 17
    await seen(api, coordinator, {**before, "spHeat": 19, "updatedAt": stamp(20)})
    assert device.device_data["spHeat"] == 17
    assert device.accepted_data["spHeat"] == 19
    reads, states = api.detail_requests, []
    coordinator.async_add_listener(lambda: states.append(device.device_data["spHeat"]))
    await _REAL_SLEEP(0.4)
    assert not coordinator._echoes and not coordinator._echo_timers
    assert states[-1] == 19
    assert api.detail_requests == reads + 1


async def test_a_missed_report_does_not_flip_it_after_the_time_either(
    api, coordinator, fast_sleep, monkeypatch
):
    """Cool, then off; the push of the old state arrives, the one of the off does not."""
    monkeypatch.setattr(coordinator_module, "ECHO_FOR", 0.2)
    api.details[LIVING] = report(17, 25, 0, mode="cool")
    device = await start(coordinator)
    api.details[LIVING] = off(17, 25, 0)
    await device.send_command({"operationMode": "off"})
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    coordinator.apply_push_update(LIVING, report(17, 25, 2, mode="cool"))
    api.details[LIVING] = off(17, 25, 6)
    await _REAL_SLEEP(0.4)
    assert not coordinator._echoes
    assert {mode for mode, *_ in states} == {"off"}


async def test_an_echo_the_record_still_shows_ends_without_a_read(
    api, coordinator, fast_sleep, monkeypatch
):
    monkeypatch.setattr(coordinator_module, "ECHO_FOR", 0.2)
    api.details[LIVING] = report(17, 25, 0, mode="heat")
    device = await start(coordinator)
    await device.send_command({"spHeat": 17})
    reads = api.detail_requests
    await _REAL_SLEEP(0.4)
    assert not coordinator._echoes and not coordinator._echo_timers
    assert api.detail_requests == reads


async def test_no_echo_is_left_after_unload_or_removal(api, coordinator, fast_sleep):
    api.details[LIVING] = report(17, 25, 0, mode="heat")
    device = await start(coordinator)
    await device.send_command({"spHeat": 17})
    assert coordinator._echo_timers
    api.zones = []
    coordinator.data = await coordinator._async_update_data()
    assert not coordinator._echoes and not coordinator._echo_timers


async def test_a_confirmed_off_does_not_uncover_an_older_command(
    api, coordinator, fast_sleep
):
    """Heat_cool, then off. The report that shows the off still has the setpoint of the
    first command in realValues: that one must not come back with its mode."""
    api.details[LIVING] = report(18, 24, 0, mode="cool")
    device = await start(coordinator)
    api.details[LIVING] = report(17, 25, 0, mode="auto")
    await device.send_command({"operationMode": "auto", "spHeat": 17, "spCool": 25})
    api.details[LIVING] = {**off(17, 25, 0), "operationMode": "off"}
    await device.send_command({"operationMode": "off"})
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    await seen(api, coordinator, {**off(17, 25, 5), "realValues": {"spCool": 24}})
    await seen(api, coordinator, off(17, 25, 9))
    assert {mode for mode, *_ in states} == {"off"}


async def test_a_value_set_elsewhere_shows_though_the_command_never_did(
    api, coordinator, fast_sleep
):
    """17/25 sent and never reported; the app sets 19/23. The verdict ends the check, and
    the command must not hide the report to the end of its window."""
    api.details[LIVING] = report(18, 24, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    api.details[LIVING] = report(19, 23, 40)
    states: list[tuple] = []
    await run_check(coordinator)
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    assert LIVING not in coordinator._checks and LIVING not in coordinator.pending
    assert shown(device) == ("auto", 19, 23)


async def test_a_one_sided_change_leaves_the_other_side_as_reported(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.ensure_future(
        device.send_command({"spHeat": 16}, preserve=("spHeat", "spCool"))
    )
    await flush()
    await seen(api, coordinator, report(17, 23, 30))  # spCool set in the app
    assert shown(device)[1] == 16
    api.send_gate.set()
    await task


async def test_a_resend_too_late_to_check_does_not_roll_back(
    api, coordinator, fast_sleep, monkeypatch
):
    device = await one_change(api, coordinator)
    states: list[tuple] = []
    await seen(api, coordinator, report(18, 24, 40))
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    monkeypatch.setattr(settle, "CHECK_DELAY", settle.DEADLINE + 1)
    await run_check(coordinator)
    assert len(api.sent) == 2 and LIVING not in coordinator._checks
    assert set(states) == {("auto", 17, 25)}


async def test_setpoints_that_may_not_have_arrived_are_not_sent_with_an_off(
    api, coordinator, fast_sleep
):
    """17/25 taken, 15.5/26.5 timed out, then off, undone: the off goes again, alone."""
    device = await one_change(api, coordinator)
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    with pytest.raises(Exception, match="cut off"):
        await device.send_command({"spHeat": 15.5, "spCool": 26.5})
    await device.send_command({"operationMode": "off"})
    await seen(api, coordinator, off(17, 25, 20))
    await seen(api, coordinator, report(17, 25, 40, mode="cool"))
    assert shown(device)[0] == "off"
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "off"}


async def test_older_setpoints_stay_covered_after_a_cut_off_request(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(18, 24, 40))
    for command in ({"fanSpeed": "low"}, {"airDirection": "auto"}):
        api.send_results = [KumoCloudUncertainError("Request timeout")]
        with pytest.raises(Exception, match="cut off"):
            await device.send_command(command)
        assert shown(device) == ("auto", 17, 25)
    now = coordinator._hold_clock()
    coordinator._hold_clock = lambda: now + 181
    assert shown(device) == ("auto", 18, 24)


async def test_turn_on_keeps_the_mode_of_a_unit_turned_on_elsewhere(
    api, coordinator, fast_sleep
):
    device = await off_behind_a_pair(api, coordinator)
    await seen(api, coordinator, off(16.5, 25, 20))
    await seen(api, coordinator, report(17.5, 22, 40, mode="cool"))
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    assert entity.hvac_mode == "cool"
    await entity.async_turn_on()
    assert sent(api)[-1]["operationMode"] == "cool"


async def test_setpoints_from_longer_ago_do_not_show(api, coordinator, fast_sleep):
    """Austin 2026-12-22: 60/80, then 64/75, off for 4 minutes, then 64/75 in heat_cool:
    17 s later the unit reported 64/80 for 5 s."""
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17.5, "spCool": 24})
    await seen(api, coordinator, report(17.5, 24, 5))
    await device.send_command({"operationMode": "off"})
    await seen(api, coordinator, off(17.5, 24, 10))
    await run_check(coordinator)
    assert LIVING not in coordinator._checks
    await device.send_command({"operationMode": "auto", "spHeat": 17.5, "spCool": 24})
    await seen(api, coordinator, report(17.5, 24, 20))
    await seen(api, coordinator, report(17.5, 26.5, 37))
    assert shown(device) == ("auto", 17.5, 24)
    # One set elsewhere meanwhile still shows, also when it then goes and returns.
    for cool in (22, 24, 22):
        await seen(api, coordinator, report(17.5, cool, 40 + cool % 5))
    assert shown(device)[2] in (22, 24)
    # If it stays, it is taken for a change made elsewhere, as before: shown, not undone.
    await seen(api, coordinator, report(17.5, 26.5, 50))
    requests = len(api.sent)
    await run_check(coordinator)
    assert shown(device) == ("auto", 17.5, 26.5) and len(api.sent) == requests


async def test_a_side_set_elsewhere_is_not_taken_for_an_older_one(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(17, 23, 20))  # spCool set in the app
    await device.send_command({"spHeat": 16})
    await seen(api, coordinator, report(16, 23, 30))
    assert shown(device) == ("auto", 16, 23)


async def test_a_mode_change_keeps_the_setpoints_that_are_shown(
    api, coordinator, fast_sleep
):
    """An older value than the check would undo is covered; a call that keeps the
    setpoints must not send it, nor make it show."""
    api.details[LIVING] = report(15.5, 26, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 18, "spCool": 24})
    await seen(api, coordinator, report(18, 24, 5))
    await run_check(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    await seen(api, coordinator, report(17, 25, 10))
    await seen(api, coordinator, report(17, 26, 20))
    assert shown(device) == ("auto", 17, 25)
    states: list[tuple] = []
    coordinator.async_add_listener(lambda: states.append(shown(device)))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17, "spCool": 25}
    assert set(states) == {("auto", 17, 25)}


async def test_a_push_does_not_end_an_echo(api, coordinator, fast_sleep):
    """A push with a new stamp and only the temperature says nothing about the command."""
    before = report(17, 25, 0, mode="heat")
    api.details[LIVING] = before
    device = await start(coordinator)
    api.details[LIVING] = {**before, "spHeat": 18}
    await device.send_command({"spHeat": 18})
    coordinator.apply_push_update(LIVING, {"roomTemp": 21, "updatedAt": stamp(2)})
    coordinator.apply_push_update(LIVING, {**before, "updatedAt": stamp(3)})
    assert device.device_data["spHeat"] == 18


async def test_an_accepted_side_is_repaired_after_a_cut_off_one(
    api, coordinator, fast_sleep
):
    """15.5/26.5 timed out, then cool at 23, undone into heat_cool: cool and 23 go again,
    the 15.5 that may never have arrived does not."""
    device = await one_change(api, coordinator)
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    with pytest.raises(Exception, match="cut off"):
        await device.send_command({"spHeat": 15.5, "spCool": 26.5})
    await device.send_command({"operationMode": "cool", "spCool": 23})
    await seen(api, coordinator, report(17, 23, 20, mode="cool"))
    await seen(api, coordinator, report(17, 25, 40))
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "cool", "spCool": 23}


async def test_older_setpoints_stay_covered_after_a_fan_command(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(15.5, 26.5, 0)
    device = await start(coordinator)
    await device.send_command({"spHeat": 17, "spCool": 25})
    await seen(api, coordinator, report(17, 25, 5))
    await seen(api, coordinator, report(17, 25, 6, mode="cool"))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 25, 10))
    await device.send_command({"fanSpeed": "low"})
    await seen(api, coordinator, {**report(17, 26.5, 20), "fanSpeed": "low"})
    assert shown(device) == ("auto", 17, 25)


async def cut_off_after_a_pair(api, coordinator) -> KumoCloudDevice:
    """18/24 held, 17/25 taken, 16/26 cut off."""
    device = await one_change(api, coordinator)
    api.send_results = [KumoCloudUncertainError("Request timeout")]
    with pytest.raises(Exception, match="cut off"):
        await device.send_command({"spHeat": 16, "spCool": 26})
    return device


async def test_a_cut_off_command_that_arrived_counts(api, coordinator, fast_sleep):
    device = await cut_off_after_a_pair(api, coordinator)
    await seen(api, coordinator, report(16, 26, 20))
    for older in (report(18, 24, 30), report(17, 25, 40)):
        await seen(api, coordinator, older)
        assert shown(device) == ("auto", 16, 26)
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "cool", "spHeat": 16, "spCool": 26}


async def test_a_mode_change_after_a_cut_off_command_carries_the_last_taken(
    api, coordinator, fast_sleep
):
    device = await cut_off_after_a_pair(api, coordinator)
    await seen(api, coordinator, report(18, 24, 30))
    assert shown(device) == ("auto", 16, 26)
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "cool", "spHeat": 17, "spCool": 25}


async def turned_on(api, coordinator) -> KumoCloudDevice:
    """Off, then on again in heat_cool; the unit comes back in cool (Austin 2026-12-22)."""
    api.details[LIVING] = off(17, 24.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 24.5, 1))  # in heat_cool at first
    await seen(api, coordinator, report(17, 24.5, 11, mode="cool"))
    return device


async def test_a_return_to_heat_cool_that_stays_in_cool_is_sent_again(
    api, coordinator, fast_sleep
):
    device = await turned_on(api, coordinator)
    assert shown(device) == ("auto", 17, 24.5)
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17, "spCool": 24.5}
    assert len(api.sent) == 2
    await seen(api, coordinator, report(17, 24.5, 20))
    await run_check(coordinator)
    assert LIVING not in coordinator._checks and len(api.sent) == 2


async def test_a_return_to_heat_cool_is_sent_again_only_once(api, coordinator, fast_sleep):
    device = await turned_on(api, coordinator)
    await run_check(coordinator)
    await seen(api, coordinator, report(17, 24.5, 20, mode="cool"))
    await run_check(coordinator)
    assert len(api.sent) == 2 and LIVING not in coordinator._checks
    assert shown(device) == ("cool", 17, 24.5)


@pytest.mark.parametrize(
    "record",
    [
        off(17, 24.5, 30),
        report(17, 22, 30, mode="cool"),
        report(17, 24.5, 30, mode="dry"),
    ],
)
async def test_a_mode_set_elsewhere_after_a_return_is_left_alone(
    api, coordinator, fast_sleep, record
):
    api.details[LIVING] = off(17, 24.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 24.5, 5))
    await seen(api, coordinator, record)
    assert shown(device)[0] == settle.commanded_mode(record)
    await run_check(coordinator)
    assert len(api.sent) == 1 and LIVING not in coordinator._checks


async def test_a_mode_command_moves_the_stamp_at_once(api, coordinator, fast_sleep):
    """The cloud's copy of an off carries a new updatedAt: the moment it took it."""
    api.details[LIVING] = report(17, 25, 0, mode="cool")
    device = await start(coordinator)
    api.clock_offset = 0.0
    taken = datetime.fromtimestamp(coordinator._cloud_time(), UTC)
    api.details[LIVING] = {
        **off(17, 25, 0), "updatedAt": taken.isoformat().replace("+00:00", "Z")
    }
    await device.send_command({"operationMode": "off"})
    assert "operationMode" in coordinator._echoes[LIVING]
    assert device.device_data["power"] == 0


async def test_a_unit_put_in_cool_later_is_not_taken_back(
    api, coordinator, fast_sleep, monkeypatch
):
    """It was in heat_cool past the time a command can be applied late: someone's."""
    api.details[LIVING] = off(17, 24.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 24.5, 5))
    coordinator._checks[LIVING].back_at -= settle.LATE_WINDOW + 1
    await seen(api, coordinator, report(17, 24.5, 40, mode="cool"))
    assert shown(device) == ("cool", 17, 24.5)
    await run_check(coordinator)
    assert len(api.sent) == 1 and LIVING not in coordinator._checks


async def test_the_guard_does_not_learn_the_mode_a_return_fell_back_to(
    api, coordinator, fast_sleep
):
    await turned_on(api, coordinator)
    assert coordinator._guards[LIVING].known["mode"] == "auto"


async def test_a_range_set_while_the_unit_fell_back_goes_with_the_mode(
    api, coordinator, fast_sleep
):
    device = await turned_on(api, coordinator)
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    assert entity.hvac_mode == "heat_cool"
    await entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}
    assert coordinator._checks[LIVING].back


async def test_an_unrelated_command_proves_nothing_about_a_cut_off_one(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    for command in ({"fanSpeed": "low"}, {"spHeat": 16, "spCool": 26}):
        api.send_results = [KumoCloudUncertainError("Request timeout")]
        with pytest.raises(Exception, match="cut off"):
            await device.send_command(command)
    await seen(api, coordinator, {**report(17, 25, 20), "fanSpeed": "low"})
    assert coordinator._holds[LIVING].uncertain
    await device.send_command({"operationMode": "cool"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "cool", "spHeat": 17, "spCool": 25}


async def test_a_read_a_newer_push_beat_does_not_end_an_echo(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = report(17, 25, 0, mode="cool")
    device = await start(coordinator)
    api.details[LIVING] = off(17, 25, 0)
    await device.send_command({"operationMode": "off"})
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    api.details[LIVING] = off(17, 25, 3)
    read = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await flush()
    coordinator.apply_push_update(LIVING, report(17, 25, 4, mode="cool"))
    gate.set()
    await read
    assert coordinator.devices[LIVING]["operationMode"] == "cool"
    assert device.device_data["power"] == 0


async def test_later_setpoints_do_not_extend_the_watch_on_a_return(
    api, coordinator, fast_sleep
):
    """Turned on, adjusted, and minutes later put in cool in the app: that stays."""
    api.details[LIVING] = off(17, 24.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 24.5, 5))
    coordinator._checks[LIVING].back_at -= settle.LATE_WINDOW + 1
    await device.send_command({"spHeat": 18, "spCool": 25})
    await seen(api, coordinator, report(18, 25, 10))
    await seen(api, coordinator, report(18, 25, 40, mode="cool"))
    assert shown(device) == ("cool", 18, 25)
    await run_check(coordinator)
    assert len(api.sent) == 2


async def test_a_return_during_a_setpoint_check_is_checked_too(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(17, 25, 10, mode="cool"))  # set in the app
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 25, 20))
    await seen(api, coordinator, report(17, 25, 30, mode="cool"))
    assert shown(device) == ("auto", 17, 25)
    await run_check(coordinator)
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17, "spCool": 25}


# ---- Austin 2026-12-22, the second long test ----------------------------------


def copy_of_auto(second: int) -> dict:
    """The cloud's copy of heat_cool sent to a unit that is off, as seen live."""
    return {
        **off(17, 24.5, second), "operationMode": "auto",
        "realValues": {"operationMode": "off"},
    }


async def turn_on_the_cloud_dropped(api, coordinator) -> KumoCloudDevice:
    """turn_on 10 s after an off: the record says auto, then off again, updatedAt still
    the moment the cloud took the command."""
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, copy_of_auto(10))
    await seen(api, coordinator, off(17, 24.5, 10))
    return device


async def test_a_turn_on_the_cloud_dropped_is_sent_again(
    api, coordinator, fast_sleep
):
    device = await turn_on_the_cloud_dropped(api, coordinator)
    assert shown(device) == ("auto", 17, 24.5)
    await run_check(coordinator)
    assert sent(api)[1:] == [{"operationMode": "auto", "spHeat": 17, "spCool": 24.5}]
    assert shown(device) == ("auto", 17, 24.5)


async def test_a_turn_on_dropped_twice_shows_as_off(
    api, coordinator, fast_sleep
):
    device = await turn_on_the_cloud_dropped(api, coordinator)
    await run_check(coordinator)
    await seen(api, coordinator, off(17, 24.5, 20))
    await run_check(coordinator)
    assert len(api.sent) == 2 and LIVING not in coordinator._checks
    assert device.device_data["power"] == 0


async def test_a_second_turn_on_the_cloud_dropped_is_sent_again(
    api, coordinator, fast_sleep
):
    """The unit took the first one; someone turned it off; the next one was dropped."""
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    call = {"operationMode": "auto", "spHeat": 17, "spCool": 24.5}
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, copy_of_auto(10))
    await seen(api, coordinator, report(17, 24.5, 12))
    assert coordinator._checks[LIVING].confirmed
    await seen(api, coordinator, off(17, 24.5, 20))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, copy_of_auto(30))
    await seen(api, coordinator, off(17, 24.5, 30))
    await run_check(coordinator)
    assert sent(api) == [call] * 3


async def test_a_range_after_a_dropped_turn_on_goes_with_the_mode(
    api, coordinator, fast_sleep
):
    device = await turn_on_the_cloud_dropped(api, coordinator)
    assert device.accepted_data["operationMode"] == "auto"  # Not reported yet.
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    await entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
    assert sent(api)[1:] == [{"operationMode": "auto", "spHeat": 16.5, "spCool": 25}]


@pytest.mark.parametrize(
    "call", [{"operationMode": "auto", "spHeat": 16.5, "spCool": 25}, {"operationMode": "heat"}]
)
@pytest.mark.parametrize("turned_on_first", [None, "autoCool", "cool"])
async def test_an_off_from_elsewhere_that_a_command_covered_stays(
    api, coordinator, fast_sleep, call, turned_on_first
):
    """Austin 2026-12-26, twice: off in the app, a report from before it, and heat_cool
    from here 5 s later. The cloud took its copy back to off, and the unit was turned on."""
    if turned_on_first:
        api.details[LIVING] = off(17, 24.5, 1)
        device = await start(coordinator)
        await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
        await seen(api, coordinator, report(17, 24.5, 5, mode=turned_on_first))
    else:
        api.details[LIVING] = running("cool", 17, 24.5, 5)
        device = await start(coordinator)
    before = len(api.sent)
    await device.send_command(dict(call))
    copy = {**off(16.5, 25, 12), "operationMode": call["operationMode"]}
    await seen(api, coordinator, {**copy, "realValues": {"operationMode": "off"}})
    coordinator._forget_shown(LIVING)  # Its window is long over by then.
    await seen(api, coordinator, off(16.5, 25, 12))
    assert device.device_data["power"] == 0
    assert not coordinator.fell_out(LIVING)
    await run_check(coordinator)
    assert len(api.sent) == before + 1


@pytest.mark.parametrize("first", ["auto", "cool"])
@pytest.mark.parametrize("mode", ["auto", "heat"])
async def test_a_second_command_before_the_unit_took_the_turn_on(
    api, coordinator, fast_sleep, first, mode
):
    """The cloud's copy says it runs by then, but the unit never did."""
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    call = {"operationMode": mode, "spHeat": 17, "spCool": 24.5}
    await device.send_command({**call, "operationMode": first})
    copy = {**copy_of_auto(10), "power": 1, "operationMode": first}
    await seen(api, coordinator, copy)
    api.details[LIVING] = {**copy, "operationMode": mode}
    await device.send_command(dict(call))
    await seen(api, coordinator, api.details[LIVING])
    coordinator._forget_shown(LIVING)  # Its window is long over by then.
    await seen(api, coordinator, off(17, 24.5, 10))
    await run_check(coordinator)
    assert sent(api)[1:] == [call] * 2


@pytest.mark.parametrize("was", ["cool", "autoCool"])
@pytest.mark.parametrize("targets", [{}, {"spHeat": 17, "spCool": 24.5}])
async def test_a_turn_on_right_after_an_off_the_record_does_not_show_yet(
    api, coordinator, fast_sleep, was, targets
):
    """The unit was told off: that it is off again is not someone's doing."""
    api.details[LIVING] = running(was, 17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    keep = {"spHeat", "spCool"} - targets.keys()
    await device.send_command({"operationMode": "auto", **targets}, preserve=keep)
    await seen(api, coordinator, copy_of_auto(10))
    await seen(api, coordinator, off(17, 24.5, 10))
    await run_check(coordinator)
    assert [c.get("operationMode") for c in sent(api)] == ["off", "auto", "auto"]


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("power", [0, 1])
async def test_only_a_range_that_names_the_mode_turns_the_unit_on_after_that(
    api, coordinator, fast_sleep, named, power
):
    """The cloud still has its copy of heat_cool, but the unit is off: someone's off."""
    api.details[LIVING] = running("cool", 17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, {**copy_of_auto(12), "power": power})
    entity = KumoCloudClimate(device)
    entity.hass = coordinator.hass
    mode = {"hvac_mode": "heat_cool"} if named else {}
    await entity.async_set_temperature(target_temp_low=62, target_temp_high=77, **mode)
    assert sent(api)[1:] == [
        {"spHeat": 16.5, "spCool": 25, **({"operationMode": "auto"} if named else {})}
    ]


def test_what_shows_that_a_unit_turned_on_is_running():
    """Its own report, not the cloud's copy of the command, which moves updatedAt."""
    copy = {"operationMode": "off"}
    for wanted, mode, second, real, still_off in (
        ("auto", "cool", 10, {}, True),  # As good as always from before an off.
        ("auto", "cool", 12, {}, False),
        ("auto", "autoHeat", 10, {}, False),
        ("auto", "auto", 20, {}, True),
        ("auto", "cool", 20, copy, True),
        ("auto", "cool", 5, {}, True),  # From before the command.
        ("auto", "cool", None, {}, True),
        ("cool", "cool", 10, {}, True),
        ("cool", "cool", 20, {}, False),
        ("cool", "off", 20, {}, True),
    ):
        check = settle.UnitCheck(started=0.0, report_stamp=at(5), back_at=10.0)
        check.mode, check.back = (None, True) if wanted == "auto" else (wanted, False)
        check.mode_sent(at(9), at(11), "off")
        stamp = None if second is None else at(second)
        record = off(17, 25, 0) if mode == "off" else running(mode, 17, 25, 0)
        check.watch_mode({**record, "realValues": real}, stamp, 12.0)
        assert check.known_off is still_off, (wanted, mode, second, real)
    check.mode_sent(at(9), at(11), "off")
    check.mode_pushed(at(12))
    assert not check.known_off


def test_a_mode_chosen_elsewhere_needs_a_report_since_the_send():
    check = settle.UnitCheck(started=0.0, back=True, report_stamp=at(10))
    dry = report(17, 25, 30, mode="dry")
    assert check.elsewhere_mode(dry, at(30))
    assert not check.elsewhere_mode(dry, at(10))
    assert not check.elsewhere_mode(dry, None)
    coming = {**dry, "realValues": {"operationMode": "autoCool"}}
    assert not check.elsewhere_mode(coming, at(30))
    assert not check.elsewhere_mode(report(17, 25, 30), at(30))


def test_a_repair_waits_while_a_newer_command_is_on_its_way():
    """Cool chosen elsewhere, not taken by the unit yet, looks like an undone off."""
    check = settle.UnitCheck(
        started=0.0, mode="off", target={"spHeat": 17.0, "spCool": 25.0}
    )
    undone = report(17, 25, 30, mode="cool")
    assert check.repair_due(undone, at(30), {"operationMode": "off"})
    coming = {**undone, "realValues": {"operationMode": "off", "power": 0}}
    assert not check.repair_due(coming, at(30), {"operationMode": "off"})
    assert not check.repair_due({**undone, "power": None}, at(30), {"operationMode": "off"})
    lost, target = report(17, 25, 30), {"spHeat": 15.5, "spCool": 26.5}
    assert check_after_pair().repair_due(lost, at(30), target)
    for real in ({"spCool": 24}, {"operationMode": "cool"}):
        coming = {**lost, "realValues": real}
        assert not check_after_pair().repair_due(coming, at(30), target)
    # Also a setpoint the repair leaves out: the range it would leave is not known yet.
    heat_only = {"spHeat": 15.5}
    assert check_after_pair().repair_due(lost, at(30), heat_only)
    coming = {**lost, "realValues": {"spCool": 24}}
    assert not check_after_pair().repair_due(coming, at(30), heat_only)


def test_the_range_a_repair_would_leave():
    limits = PROFILE[0]
    assert settle.invalid_range({"spHeat": 15.5, "spCool": 26.5}, limits) is None
    assert "below" in settle.invalid_range({"spHeat": 21, "spCool": 20}, limits)
    assert "below" in settle.invalid_range({"spHeat": 21, "spCool": 21}, limits)
    assert "not known" in settle.invalid_range({"spHeat": 21}, limits)
    assert "0.5 steps" in settle.invalid_range({"spHeat": 20.3, "spCool": 25}, limits)
    assert "0.5 steps" in settle.invalid_range({"spHeat": 17, "spCool": 32}, limits)
    # No profile: the climate entity's own defaults.
    assert "0.5 steps" in settle.invalid_range({"spHeat": 15.5, "spCool": 25}, None)


def test_a_stage_from_before_the_send_proves_nothing():
    check = settle.UnitCheck(started=0.0, back=True, report_stamp=at(10))
    check.watch_mode(report(17, 25, 10), at(10), 1.0)
    assert not check.confirmed
    check.watch_mode(report(17, 25, 11), at(11), 1.0)
    assert check.confirmed


def turned_on_check(**more) -> UnitCheck:
    """Heat_cool sent at second 10 to a unit that was off, taken by the cloud then."""
    check = UnitCheck(
        started=0.0, back=True, from_off=True, report_stamp=at(5), back_at=10.0, **more
    )
    check.mode_sent(at(10), at(11), "off")
    return check


def test_an_off_reported_right_after_a_turn_on_can_be_from_before_it():
    off_again = {**report(17, 25, 12, mode="off"), "power": 0}
    check = turned_on_check()
    assert check.still_off(off_again, at(12), 12.0)
    assert not check.still_off(off_again, at(5), 12.0)  # The record from before.
    assert not check.still_off(off_again, None, 12.0)
    assert not check.still_off(off_again, at(12), 41.0)
    assert not check.still_off(report(17, 25, 12), at(12), 12.0)
    check.took = at(12)  # The cloud took its copy back.
    assert not check.still_off(off_again, at(12), 12.0)
    check.took, check.confirmed = None, True
    assert not check.still_off(off_again, at(12), 12.0)
    running = turned_on_check()
    running.from_off = False
    assert not running.still_off(off_again, at(12), 12.0)


def test_an_off_that_stays_is_someones():
    off_again = {**report(17, 25, 12, mode="off"), "power": 0}
    check = turned_on_check()
    for second, now in ((12, 40.0), (5, 41.0)):  # Too soon; from before the turn-on.
        assert not check.watch_mode(off_again, at(second), now)
        assert check.back
    copy = {**report(17, 25, 12, mode="auto"), "power": 0}
    assert not check.watch_mode(copy, at(12), 41.0)
    on = turned_on_check()
    on.confirmed = True  # Once the unit has said it is on, at once.
    assert on.watch_mode(off_again, at(12), 20.0)
    assert check.watch_mode(off_again, at(12), 41.0)
    assert not check.back


def test_a_newer_mode_on_its_way_leaves_the_check_as_it_was():
    """watch_copy only says so: the caller may still find the mode to be a copy of
    ours, and then the check goes on as it was, still following heat_cool's own."""
    check = turned_on_check()
    cool = {**report(17, 25, 20, mode="cool"), "realValues": {"operationMode": "off"}}
    assert check.watch_copy(cool, at(20), at(20))
    assert check.back and (check.confirmed, check.took) == (False, None)


def test_the_clouds_copy_of_a_turn_on_is_not_the_units_report():
    """It moves updatedAt by itself, and realValues can be empty in it."""
    check = turned_on_check()
    check.watch_copy(report(17, 25, 20, mode="auto"), at(20), at(20))
    assert (check.confirmed, check.took) == (False, at(20))  # No stage: not the unit's.
    check.watch_copy(report(17, 25, 21), at(21), at(21))
    assert (check.confirmed, check.took) == (True, None)
    off = {**report(17, 25, 11, mode="off"), "power": 0}
    check = UnitCheck(started=0.0, mode="off", report_stamp=at(5))
    check.mode_sent(at(10), at(11), "cool")
    check.watch_copy(off, at(11), at(12))
    assert (check.confirmed, check.took) == (False, at(11))
    check.watch_copy(off, at(12), at(13))
    assert (check.confirmed, check.took) == (True, None)


async def test_a_pushed_stage_shows_that_the_unit_took_heat_cool(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, copy_of_auto(10))
    check = coordinator._checks[LIVING]
    assert not check.confirmed
    coordinator.apply_push_update(LIVING, report(17, 24.5, 12))
    assert check.confirmed and check.took is None


@pytest.mark.parametrize("changes", [{"operationMode": "off", "power": 0}, {"power": 0}])
async def test_a_late_read_does_not_bring_the_clouds_copy_back(
    api, coordinator, fast_sleep, changes
):
    """A read shows the copy, but an undated off was pushed while it was out."""
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await flush()
    api.details[LIVING] = copy_of_auto(10)
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    read = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await flush()
    coordinator.apply_push_update(LIVING, changes)
    gate.set()
    await read
    assert coordinator._checks[LIVING].took is None
    await seen(api, coordinator, copy_of_auto(10))
    assert coordinator._checks[LIVING].took is not None  # Read after the push.


async def test_a_turn_on_still_on_its_way_is_not_sent_again(api, coordinator, fast_sleep):
    device = await turn_on_the_cloud_dropped(api, coordinator)
    await seen(api, coordinator, copy_of_auto(10))
    await run_check(coordinator)
    assert len(api.sent) == 1 and coordinator._checks[LIVING].retries == 1
    assert shown(device) == ("auto", 17, 24.5)


async def test_an_off_never_seen_as_dropped_is_left_alone(api, coordinator, fast_sleep):
    """No copy of the command was read: nothing shows that this off is not someone's."""
    api.details[LIVING] = off(17, 24.5, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    for second in (5, 10):
        await seen(api, coordinator, off(17, 24.5, second))
    await run_check(coordinator)
    assert len(api.sent) == 1


async def test_an_off_pushed_while_the_check_reads_stays(api, coordinator, fast_sleep):
    await turn_on_the_cloud_dropped(api, coordinator)
    check = coordinator._checks[LIVING]
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    read = asyncio.ensure_future(coordinator._settle(LIVING, check, check.arm))
    await flush()
    coordinator.apply_push_update(LIVING, off(17, 24.5, 30))
    gate.set()
    await read
    await flush()
    assert len(api.sent) == 1


async def test_an_undated_off_pushed_after_a_dropped_turn_on_stays(
    api, coordinator, fast_sleep
):
    """Without its own updatedAt nothing shows that it is the cloud's old off."""
    await turn_on_the_cloud_dropped(api, coordinator)
    coordinator.apply_push_update(LIVING, {"operationMode": "off", "power": 0})
    await run_check(coordinator)
    assert len(api.sent) == 1


@pytest.mark.parametrize("missing", [{}, {"spHeat": None, "spCool": None}])
def test_a_running_unit_without_setpoints_is_not_taken_for_an_undone_off(missing):
    check = settle.UnitCheck(
        started=0.0, mode="off", target={"spHeat": 17.0, "spCool": 25.0}
    )
    record = {"power": 1, "operationMode": "heat", **missing}
    assert not check.undone(record)
    assert check.undone({**record, "spHeat": 17, "spCool": 25})


async def test_an_off_seen_before_the_repair_goes_out_stops_it(
    api, coordinator, fast_sleep
):
    await turn_on_the_cloud_dropped(api, coordinator)
    check = coordinator._checks[LIVING]
    coordinator.apply_push_update(LIVING, off(17, 24.5, 30))
    await coordinator._repair(
        LIVING, {"operationMode": "auto", "spHeat": 17, "spCool": 24.5},
        (check, check.generation),
    )
    assert len(api.sent) == 1


async def test_an_off_set_elsewhere_after_a_turn_on_stays(api, coordinator, fast_sleep):
    device = await turn_on_the_cloud_dropped(api, coordinator)
    await seen(api, coordinator, off(17, 24.5, 30))
    await run_check(coordinator)
    assert len(api.sent) == 1 and LIVING not in coordinator._checks
    assert device.device_data["power"] == 0


async def test_a_value_from_the_app_that_a_call_replaced_is_not_left_standing(
    api, coordinator, fast_sleep
):
    """Two changes ago 24.5; the app brings it back; a bare heat_cool call sends the
    26.5 shown; 24 s later the unit is on the app's 24.5 again."""
    device = await one_change(api, coordinator)
    target = coordinator._checks[LIVING].target["spCool"]
    coordinator._recent[LIVING].setdefault("spCool", {})[22.0] = 10**9
    coordinator._checks[LIVING].older = {"spCool": [22.0]}
    await seen(api, coordinator, report(17, 22, 20))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1] == {"operationMode": "auto", "spHeat": 17, "spCool": target}
    await seen(api, coordinator, report(17, target, 25))
    await seen(api, coordinator, report(17, 22, 40))
    assert shown(device) == ("auto", 17, target)
    before = len(api.sent)
    await run_check(coordinator)
    assert sent(api)[before:] == [{"spHeat": 17, "spCool": target}]


async def test_a_value_from_the_app_that_a_call_kept_is_not_undone(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(17, 28, 20))  # never had before: someone's
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1]["spCool"] == 28
    await seen(api, coordinator, report(17, 28, 40))
    before = len(api.sent)
    await run_check(coordinator)
    assert len(api.sent) == before and shown(device) == ("auto", 17, 28)


async def test_a_value_a_call_kept_is_followed_from_there(api, coordinator, fast_sleep):
    """The app chose 28 and a bare heat_cool call kept it: when 22 comes back, 28 is
    shown and sent, not the 25 from before."""
    device = await one_change(api, coordinator)
    await seen(api, coordinator, report(17, 22, 20))
    await device.send_command({"spCool": 25})
    await seen(api, coordinator, report(17, 25, 25))
    await seen(api, coordinator, report(17, 28, 30))
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    assert sent(api)[-1]["spCool"] == 28
    await seen(api, coordinator, report(17, 28, 35))
    await seen(api, coordinator, report(17, 22, 40))
    assert shown(device) == ("auto", 17, 28)
    await run_check(coordinator)
    assert sent(api)[-1] == {"spHeat": 17, "spCool": 28}


@pytest.mark.parametrize("newer", ["an off in the app", "an off from Home Assistant"])
async def test_a_newer_off_stops_a_repair_whose_request_still_waits(
    api, coordinator, fast_sleep, newer
):
    """The request can wait a minute for the rate limit, or for a new token."""
    device = await turn_on_the_cloud_dropped(api, coordinator)
    api.send_gate = asyncio.Event()
    check = coordinator._checks[LIVING]
    await coordinator._settle(LIVING, check, check.arm)
    await flush()
    call = None
    if newer == "an off in the app":
        coordinator.apply_push_update(LIVING, off(17, 24.5, 30))
    else:
        call = asyncio.ensure_future(device.send_command({"operationMode": "off"}))
        await flush()
    api.send_gate.set()
    await flush()
    if call:
        await call
    assert sent(api)[1:] == ([{"operationMode": "off"}] if call else [])
    coordinator._end_check(LIVING, None)


async def test_a_refused_off_keeps_the_new_setpoints_shown(api, coordinator, fast_sleep):
    """Heat_cool with a new range, then an off the cloud refuses, before the unit has
    reported either: nothing jumps back to what it had in cool."""
    api.details[LIVING] = report(18, 23, 0, mode="cool")
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto", "spHeat": 17, "spCool": 25})
    assert shown(device) == ("auto", 17, 25)
    api.send_results = [KumoCloudConnectionError("HTTP error: 400")]
    with pytest.raises(KumoCloudConnectionError):
        await device.send_command({"operationMode": "off"})
    assert shown(device) == ("auto", 17, 25)
    assert not coordinator._checks[LIVING].back


async def test_a_mode_chosen_after_the_unit_fell_out_stays(api, coordinator, fast_sleep):
    """Turned on, back in cool by itself, and minutes later put in heat in the app."""
    api.details[LIVING] = off(17, 24.5, 0)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto"}, preserve=("spHeat", "spCool"))
    await seen(api, coordinator, report(17, 24.5, 5))
    await seen(api, coordinator, report(17, 24.5, 15, mode="cool"))
    assert shown(device) == ("auto", 17, 24.5)
    coordinator._checks[LIVING].back_at -= settle.LATE_WINDOW + 1
    await seen(api, coordinator, report(17, 24.5, 130, mode="heat"))
    assert shown(device) == ("heat", 17, 24.5)
    await run_check(coordinator)
    assert len(api.sent) == 1


async def test_a_newer_setpoint_in_the_app_stops_a_repair_that_still_waits(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    api.details[LIVING] = report(18, 24, 50)
    api.send_gate = asyncio.Event()
    check = coordinator._checks[LIVING]
    await coordinator._settle(LIVING, check, check.arm)
    await flush()
    coordinator.apply_push_update(LIVING, report(18, 27, 60))
    api.send_gate.set()
    await flush()
    assert len(api.sent) == 1
    assert device.device_data["spCool"] == 27


async def test_a_repair_of_setpoints_never_takes_heat_cool_along(
    api, coordinator, fast_sleep, monkeypatch, caplog
):
    """That is for a range someone asked for. A repair is judged again later."""
    await waiting_repair(api, coordinator)
    coordinator.apply_push_update(LIVING, report(18, 27, 60))
    monkeypatch.setattr(coordinator, "fell_out", lambda serial: True)
    api.send_gate.set()
    await flush()
    assert len(api.sent) == 1
    assert "failed" not in caplog.text


async def test_a_repair_does_not_share_a_request_with_a_fan_call(
    api, coordinator, fast_sleep
):
    device = await one_change(api, coordinator)
    api.details[LIVING] = report(18, 24, 50)
    check = coordinator._checks[LIVING]
    repair = coordinator._repair(
        LIVING, {"spHeat": 17, "spCool": 25}, (check, check.generation)
    )
    await asyncio.gather(device.send_command({"fanSpeed": "low"}), repair)
    assert sent(api)[1:] == [{"fanSpeed": "low"}]
    assert LIVING in coordinator._check_timers  # Judged again later.


# ---- any mode command the cloud drops, with no heat_cool command near ----------


def running(mode: str, sp_heat: float, sp_cool: float, second: int, **more) -> dict:
    return {**report(sp_heat, sp_cool, second, mode=mode), **more}


DROPS = {
    # name: (the unit before, the call, the cloud's copy, the record after the drop,
    #        what is sent again)
    "off": (
        running("cool", 18, 24, 5),
        {"operationMode": "off"},
        {**off(18, 24, 10), "realValues": {"operationMode": "cool", "power": 1}},
        running("cool", 18, 24, 10),
        {"operationMode": "off"},
    ),
    "cool from off": (
        off(18, 24, 5),
        {"operationMode": "cool", "spCool": 22},
        {**off(18, 22, 10), "operationMode": "cool",
         "realValues": {"operationMode": "off", "spCool": 24}},
        off(18, 24, 10),
        {"operationMode": "cool", "spCool": 22},
    ),
    "heat from cool": (
        running("cool", 18, 24, 5),
        {"operationMode": "heat", "spHeat": 20},
        running("heat", 20, 24, 5, realValues={"operationMode": "cool", "spHeat": 18}),
        running("cool", 18, 24, 5),
        {"operationMode": "heat", "spHeat": 20},
    ),
    "dry": (
        running("cool", 18, 24, 5),
        {"operationMode": "dry"},
        running("dry", 18, 24, 5, realValues={"operationMode": "cool"}),
        running("cool", 18, 24, 5),
        {"operationMode": "dry"},
    ),
}


@pytest.mark.parametrize("name", DROPS)
async def test_any_mode_the_cloud_dropped_is_sent_again_once(
    api, coordinator, fast_sleep, name
):
    before, call, copy, after, repair = DROPS[name]
    api.details[LIVING] = before
    device = await start(coordinator)
    await device.send_command(dict(call))
    await seen(api, coordinator, copy)
    states = []
    coordinator.async_add_listener(
        lambda: states.append(settle.commanded_mode(device.device_data))
    )
    coordinator._forget_shown(LIVING)  # Its window is long over by then.
    await seen(api, coordinator, after)
    assert {key: device.device_data[key] for key in call if key != "operationMode"} == {
        key: value for key, value in call.items() if key != "operationMode"
    }
    await run_check(coordinator)
    assert sent(api) == [call, repair]
    assert set(states) == {call["operationMode"]}
    assert LIVING not in coordinator._checks


@pytest.mark.parametrize(
    "later",
    [
        running("cool", 18, 24, 55),  # turned on again in the app, same setpoints
        running("heat", 18, 24, 55),
        off(18, 24, 55),  # it stayed off
        running("autoCool", 18, 24, 55),
    ],
)
async def test_a_mode_the_unit_took_is_never_sent_again(
    api, coordinator, fast_sleep, later
):
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    await seen(
        api, coordinator, {**off(18, 24, 10), "realValues": {"operationMode": "cool"}}
    )
    await seen(api, coordinator, off(18, 24, 12))
    coordinator._forget_shown(LIVING)
    await seen(api, coordinator, later)
    assert settle.commanded_mode(device.device_data) == settle.commanded_mode(later)
    await run_check(coordinator)
    assert len(api.sent) == 1 and LIVING not in coordinator._checks


async def test_a_mode_still_waiting_in_the_cloud_is_read_again(
    api, coordinator, fast_sleep
):
    """The cloud keeps a command the unit never took for about 150 s."""
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    copy = {**off(18, 24, 10), "realValues": {"operationMode": "cool", "power": 1}}
    await seen(api, coordinator, copy)
    await run_check(coordinator)
    assert coordinator._checks[LIVING].retries == 1 and len(api.sent) == 1
    await seen(api, coordinator, running("cool", 18, 24, 10))
    await run_check(coordinator)
    assert sent(api)[1:] == [{"operationMode": "off"}]


async def test_a_setpoint_set_back_after_a_plain_mode_change_shows_at_once(
    api, coordinator, fast_sleep
):
    """Cool at 22, put back on 24 in the app: nothing hides or undoes that."""
    api.details[LIVING] = running("heat", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool", "spCool": 22})
    await seen(api, coordinator, running("cool", 18, 22, 10))
    await seen(api, coordinator, running("cool", 18, 24, 50))
    assert device.device_data["spCool"] == 24
    assert coordinator.accepted_state(LIVING)["spCool"] == 24
    await run_check(coordinator)
    assert len(api.sent) == 1


async def test_a_target_after_a_plain_mode_change_goes_along_with_the_repair(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = off(18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool"})
    copy = {**off(18, 24, 10), "operationMode": "cool",
            "realValues": {"operationMode": "off"}}
    await seen(api, coordinator, copy)
    await device.send_command({"spCool": 22})
    await seen(api, coordinator, {**copy, "spCool": 22})
    await seen(api, coordinator, off(18, 24, 10))
    await run_check(coordinator)
    assert sent(api)[2:] == [{"operationMode": "cool", "spCool": 22}]


async def test_a_range_after_the_app_chose_heat_cool_gets_its_own_check(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = off(18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool"})
    await seen(api, coordinator, running("cool", 18, 24, 10))
    await seen(api, coordinator, report(18, 24, 40))  # heat_cool, in the app
    await device.send_command({"spHeat": 17, "spCool": 25})
    check = coordinator._checks[LIVING]
    assert check.mode is None and check.target == {"spHeat": 17, "spCool": 25}


async def test_turn_on_after_a_plain_off_is_not_taken_for_an_undone_one(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    assert LIVING in coordinator._checks and not coordinator.meant_off(LIVING)


async def test_heat_cool_dropped_by_the_cloud_to_a_unit_in_cool_is_sent_again(
    api, coordinator, fast_sleep
):
    """Also minutes later: the record going back to cool is not someone's choice."""
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "auto", "spHeat": 17, "spCool": 25})
    await seen(api, coordinator, running(
        "auto", 17, 25, 5, realValues={"operationMode": "cool", "spHeat": 18}
    ))
    coordinator._checks[LIVING].back_at -= settle.LATE_WINDOW + 1
    await seen(api, coordinator, running("cool", 18, 24, 5))
    assert shown(device) == ("auto", 17, 25)
    await run_check(coordinator)
    assert sent(api)[1:] == [{"operationMode": "auto", "spHeat": 17, "spCool": 25}]


async def waiting_repair(api, coordinator) -> KumoCloudDevice:
    """A lost range; the request that repairs it waits (a new token, the rate limit)."""
    device = await one_change(api, coordinator)
    api.details[LIVING] = report(18, 24, 50)
    api.send_gate = asyncio.Event()
    check = coordinator._checks[LIVING]
    await coordinator._settle(LIVING, check, check.arm)
    await flush()
    return device


@pytest.mark.parametrize(
    "newer",
    [
        report(18, 24, 55, mode="cool"),  # cool chosen in the app, same setpoints
        report(17, 25, 55),  # the unit took the setpoints after all
    ],
)
async def test_a_repair_no_longer_called_for_is_not_sent(
    api, coordinator, fast_sleep, newer
):
    await waiting_repair(api, coordinator)
    last_send = coordinator._last_send[LIVING]
    coordinator.apply_push_update(LIVING, newer)
    api.send_gate.set()
    await flush()
    assert len(api.sent) == 1
    assert LIVING in coordinator._check_timers  # Judged again.
    assert coordinator._last_send.get(LIVING, 0) <= last_send


async def test_a_repair_still_called_for_is_sent(api, coordinator, fast_sleep):
    await waiting_repair(api, coordinator)
    coordinator.apply_push_update(LIVING, report(18, 24, 55))
    api.send_gate.set()
    await flush()
    assert sent(api)[1:] == [{"spHeat": 17, "spCool": 25}]


async def test_a_running_mode_chosen_after_the_unit_reported_ours_stays(
    api, coordinator, fast_sleep
):
    """Heat from Home Assistant, taken; then cool in the app, whose copy leaves
    updatedAt alone. The report came by push, which does not say what is pending."""
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "heat"})
    copy = running("heat", 18, 24, 5, realValues={"operationMode": "cool"})
    await seen(api, coordinator, copy)
    coordinator.apply_push_update(LIVING, running("heat", 18, 24, 12))
    await seen(api, coordinator, running(
        "cool", 18, 24, 12, realValues={"operationMode": "heat"}
    ))
    # Someone's newer mode on its way: the check is over at once.
    assert LIVING not in coordinator._checks
    await seen(api, coordinator, running("cool", 18, 24, 12))
    assert len(api.sent) == 1 and LIVING not in coordinator._checks
    assert device.device_data["operationMode"] == "cool"


async def test_a_copy_after_the_units_report_is_someone_elses(
    api, coordinator, fast_sleep
):
    """Off, taken. On again in the app, then off again there, which the cloud drops."""
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    await seen(api, coordinator, off(18, 24, 10))
    await seen(api, coordinator, running("cool", 18, 24, 30))
    await seen(
        api, coordinator, {**off(18, 24, 40), "realValues": {"operationMode": "cool"}}
    )
    await seen(api, coordinator, running("cool", 18, 24, 40))
    await run_check(coordinator)
    assert len(api.sent) == 1


async def test_a_dropped_mode_is_not_sent_to_a_disconnected_unit(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    copy = {**off(18, 24, 10), "realValues": {"operationMode": "cool"}}
    await seen(api, coordinator, copy)
    gone = running("cool", 18, 24, 10, connected=False)
    check = coordinator._checks[LIVING]
    assert check.judge(gone, at(10)).result == settle.WAIT
    api.details[LIVING] = gone
    for _ in range(settle.MAX_RETRIES + 1):
        await run_check(coordinator)
    assert len(api.sent) == 1
    # Still shown: the reconnect guard puts the unit back in it.
    assert coordinator._guards[LIVING].watch is not None
    assert device.device_data["power"] == 0


async def test_a_plain_mode_check_ends_after_one_read_and_has_a_watchdog(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = running("cool", 18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "off"})
    assert LIVING in coordinator._check_timers and LIVING in coordinator._check_watchdogs
    await seen(api, coordinator, off(18, 24, 12))
    reads = api.detail_requests
    await run_check(coordinator)
    assert api.detail_requests == reads + 1
    assert LIVING not in coordinator._checks and LIVING not in coordinator._check_timers


async def test_a_mode_from_the_app_after_a_plain_one_is_what_a_reconnect_restores(
    api, coordinator, fast_sleep
):
    api.details[LIVING] = off(18, 24, 5)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool"})
    await seen(api, coordinator, running("cool", 18, 24, 12))
    assert LIVING in coordinator._checks
    await seen(api, coordinator, running("heat", 18, 24, 30))
    assert coordinator._guards[LIVING].known["mode"] == "heat"

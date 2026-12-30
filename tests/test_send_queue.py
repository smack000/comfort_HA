"""Commands: order, merging, pending state, failures, cancellation, the window."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ServiceValidationError

from custom_components.kumo_cloud import coordinator as coordinator_module
from custom_components.kumo_cloud.api import (
    KumoCloudAuthError,
    KumoCloudConnectionError,
    KumoCloudError,
)
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import KumoCloudDevice

from .conftest import _REAL_SLEEP, LIVING, PROFILE, detail

# Pairs of setpoints sent seconds apart; the wait between them is test_hold.py's.
pytestmark = pytest.mark.usefixtures("no_hold")

MODE = {"operationMode": "auto", "spCool": 24.5, "spHeat": 21.5}
SCHEDULE = {"spCool": 23.5, "spHeat": 20.0}
MANUAL = {"spCool": 22.0, "spHeat": 18.0}


async def start(coordinator) -> KumoCloudDevice:
    coordinator.data = await coordinator._async_update_data()
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def climate(lite_hass, device) -> KumoCloudClimate:
    entity = KumoCloudClimate(device)
    entity.hass = lite_hass
    entity.async_write_ha_state = lambda: None
    return entity


def sent(api) -> list[dict]:
    return [commands for _, commands in api.sent]


async def test_scheduler_pattern_mode_then_setpoints(api, coordinator, fast_sleep):
    """Replays Austin 2026-11-28 19:00:00: set_hvac_mode, then set_temperature 5 ms later.

    Log: 19:00:00.286 Sent {'operationMode': 'auto', 'spCool': 24.5, 'spHeat': 21.5}
         19:00:01.286 Rate limiting ...: waiting 3.7s before next command
         19:00:05.087 Sent {'spCool': 23.5, 'spHeat': 20.0}
    """
    device = await start(coordinator)
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        await asyncio.gather(first, device.send_command(dict(SCHEDULE)))

    assert sent(api) == [MODE, SCHEDULE]
    assert any(3.0 < delay <= 5.0 for delay in fast_sleep), fast_sleep


async def test_failed_send_does_not_strand_the_queued_command(api, coordinator, fast_sleep):
    """A queued command must not go out AFTER a later, newer one."""
    device = await start(coordinator)
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]

    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        results = await asyncio.gather(
            first, device.send_command(dict(SCHEDULE)), return_exceptions=True
        )
    assert isinstance(results[0], KumoCloudConnectionError)
    assert results[1] is None  # its own send worked: no error for it

    await device.send_command(dict(MANUAL))  # ...later, a manual change
    assert sent(api) == [MODE, SCHEDULE, MANUAL]


async def test_error_reaches_every_caller_of_the_failed_batch(api, coordinator, fast_sleep):
    """Two calls merged into one send that fails: both raise; the one before does not."""
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    second = asyncio.create_task(device.send_command({"spCool": 25.0}))
    third = asyncio.create_task(device.send_command({"spHeat": 19.0}))
    await settle()
    api.send_results = [None, KumoCloudConnectionError("HTTP error: 500")]
    api.send_gate.set()
    async with asyncio.timeout(5):
        results = await asyncio.gather(first, second, third, return_exceptions=True)
    assert results[0] is None
    assert isinstance(results[1], KumoCloudConnectionError)
    assert isinstance(results[2], KumoCloudConnectionError)
    assert sent(api) == [MODE, {"spCool": 25.0, "spHeat": 19.0}]
    # The refused values are not shown; the accepted mode still is.
    state = device.device_data
    assert (state["spCool"], state["spHeat"]) == (24.5, 21.5)


async def test_failed_send_drops_its_optimistic_values(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]
    task = asyncio.create_task(device.send_command(dict(MANUAL)))
    await settle()
    assert device.device_data["spCool"] == 22.0  # shown while it is out
    api.send_gate.set()
    with pytest.raises(KumoCloudConnectionError):
        async with asyncio.timeout(5):
            await task
    assert device.device_data["spCool"] == 23.5  # cloud value again
    assert device.device_data["spHeat"] == 20
    assert not coordinator.pending


async def test_accepted_command_shows_until_a_report_shows_it(api, coordinator, fast_sleep):
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    assert coordinator.devices[LIVING]["spCool"] == 23.5  # the cloud has not caught up
    assert device.device_data["spCool"] == 22.0  # the command is shown over it
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["spCool"] == 22.0
    api.details[LIVING] = detail(spCool=22.0, spHeat=18.0)
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending
    api.details[LIVING] = detail(spCool=26.0)  # changed at the remote afterwards
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["spCool"] == 26.0


async def test_report_clears_only_leading_commands(api, coordinator, fast_sleep):
    """A then B: a report showing A clears A, and B is still shown."""
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0, "spHeat": 18.0})
    await device.send_command({"spCool": 25.0})
    api.details[LIVING] = detail(spCool=25.0)  # shows B but not A's spHeat
    await coordinator.async_refresh_device(LIVING)
    assert len(coordinator.pending[LIVING]) == 2  # A is first and not shown
    api.details[LIVING] = detail(spCool=22.0, spHeat=18.0)  # the cloud has done A
    await coordinator.async_refresh_device(LIVING)
    assert len(coordinator.pending[LIVING]) == 1
    assert device.device_data["spCool"] == 25.0


async def test_report_read_before_the_send_does_not_confirm_it(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.create_task(device.send_command({"spCool": 22.0}))
    await settle()
    api.details[LIVING] = detail(spCool=22.0)  # set at the remote meanwhile
    await coordinator.async_refresh_device(LIVING)
    api.details[LIVING] = detail(spCool=23.5)  # and back
    api.send_gate.set()
    async with asyncio.timeout(5):
        await task
    await coordinator.async_refresh_device(LIVING)  # lags the command
    assert device.device_data["spCool"] == 22.0


async def test_cancelled_sender_does_not_drop_the_queued_command(api, coordinator, fast_sleep):
    """Cancelling the call whose send is out takes nobody's command with it.

    Its request still goes out, once, and the queued command after it.
    """
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    second = asyncio.create_task(device.send_command(dict(SCHEDULE)))
    await settle()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    api.details[LIVING] = detail(operationMode="heat")  # MODE not done (yet)
    api.send_gate.set()
    async with asyncio.timeout(5):
        await second
    assert sent(api) == [MODE, SCHEDULE]
    # MODE reached the cloud, so it stays shown, with SCHEDULE after it.
    assert [c.commands for c in coordinator.pending[LIVING]] == [MODE, SCHEDULE]


async def test_cancelled_sender_request_still_carries_the_riders(
    api, coordinator, fast_sleep
):
    """A's send also carries B's command; A is cancelled while it is out.

    The request runs to its end: B's command goes out once, in it, and B
    gets its result.
    """
    device = await start(coordinator)
    api.send_gate = first_gate = asyncio.Event()
    earlier = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    a = asyncio.create_task(device.send_command({"spCool": 25.0}))
    b = asyncio.create_task(device.send_command({"spHeat": 19.0}))
    await settle()
    api.send_gate = asyncio.Event()  # holds the next send, A's batch
    first_gate.set()
    async with asyncio.timeout(5):
        await earlier
        while coordinator.pending[LIVING][1].state != "in_flight":  # A's batch is out
            await asyncio.sleep(0)
    assert coordinator.pending[LIVING][2].state == "in_flight"  # B rides with it
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a
    api.send_gate.set()
    async with asyncio.timeout(5):
        await b
    assert sent(api) == [MODE, {"spCool": 25.0, "spHeat": 19.0}]


async def test_cancelled_queued_caller_sends_nothing(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    second = asyncio.create_task(device.send_command({"spCool": 30.0}))
    await settle()
    assert device.device_data["spCool"] == 30.0
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert device.device_data["spCool"] == 24.5  # MODE's value, not the cancelled one
    api.send_gate.set()
    async with asyncio.timeout(5):
        await first
    assert sent(api) == [MODE]


async def test_commands_arriving_while_queued_merge_last_write_wins(api, coordinator, fast_sleep):
    device = await start(coordinator)
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        await asyncio.gather(
            first,
            device.send_command({"spCool": 25.0, "spHeat": 20.0}),
            device.send_command({"spCool": 24.0}),
        )
    assert sent(api) == [MODE, {"spCool": 24.0, "spHeat": 20.0}]


@pytest.mark.usefixtures("no_cover")
async def test_window_ends_and_unit_is_read_again(api, coordinator, fast_sleep, monkeypatch):
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    assert device.device_data["spCool"] == 22.0
    calls = api.calls.count("get_zones")
    await _REAL_SLEEP(0.2)
    await settle()
    assert device.device_data["spCool"] == 23.5  # never reported: the real value
    assert not coordinator.pending
    assert api.calls.count("get_zones") == calls + 1


@pytest.mark.usefixtures("no_cover")
async def test_window_does_not_drop_a_command_not_yet_sent(
    api, coordinator, fast_sleep, monkeypatch
):
    """The window starts when the cloud accepts the command, not when it was asked for."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.1)
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    polls = api.calls.count("get_zones")
    task = asyncio.create_task(device.send_command(dict(MANUAL)))
    await _REAL_SLEEP(0.3)  # longer than the window, still not sent
    assert device.device_data["spCool"] == 22.0
    assert api.calls.count("get_zones") - polls <= 1  # no reads back to back
    api.send_gate.set()
    async with asyncio.timeout(5):
        await task
    await _REAL_SLEEP(0.03)
    assert device.device_data["spCool"] == 22.0  # its window has just started
    await _REAL_SLEEP(0.2)
    await settle()
    assert device.device_data["spCool"] == 23.5


async def test_401_on_a_command_refreshes_the_token_and_sends_once_more(
    api, coordinator, fast_sleep
):
    device = await start(coordinator)
    api.send_results = [KumoCloudAuthError("Authentication failed")]
    await device.send_command(dict(MANUAL))
    assert sent(api) == [MANUAL, MANUAL]
    assert "refresh" in api.calls
    assert device.device_data["spCool"] == 22.0


async def test_reauthentication_is_one_at_a_time(api, coordinator):
    inside = 0
    most = 0

    async def refresh():
        nonlocal inside, most
        inside += 1
        most = max(most, inside)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        inside -= 1

    api.refresh_access_token = refresh
    async with asyncio.timeout(5):
        await asyncio.gather(coordinator._reauthenticate(), coordinator._reauthenticate())
    assert most == 1


async def test_removed_unit_is_forgotten(api, coordinator, fast_sleep):
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    api.zones = []
    await coordinator._async_update_data()
    assert device.device_data == {}
    assert not coordinator.pending


# --- the climate entity on top of the queue ----------------------------------


async def test_turn_on_from_off_then_set_temperature(lite_hass, api, coordinator, fast_sleep):
    """Austin's pattern: turn_on, then set_temperature at once.

    Before the fix the turn_on showed operationMode cool but power still 0,
    so the entity stayed off and set_temperature, reading mode off, sent nothing.
    """
    api.details = {LIVING: detail(power=0, operationMode="off")}
    entity = climate(lite_hass, await start(coordinator))
    assert entity.hvac_mode == HVACMode.OFF
    await entity.async_turn_on()
    assert entity.hvac_mode == HVACMode.COOL
    await entity.async_set_temperature(temperature=72)
    assert sent(api)[-1]["spCool"] == 22.5


async def test_setpoint_outside_the_mode_range_is_refused(lite_hass, api, coordinator):
    """52 F is inside min_temp (heat goes to 10 C) but below cool's 16 C (61 F)."""
    api.details = {LIVING: detail(operationMode="cool")}
    entity = climate(lite_hass, await start(coordinator))
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(temperature=52)
    assert api.sent == []
    api.details = {LIVING: detail(operationMode="heat")}
    await coordinator.async_refresh_device(LIVING)
    await entity.async_set_temperature(temperature=52)  # 11 C: fine in heat
    assert sent(api)[-1]["spHeat"] == 11.0


async def test_heat_cool_range_checks_each_side(lite_hass, api, coordinator, fast_sleep):
    """60 F low is Austin's normal heat_cool range; 89 F high is above cool's 31 C."""
    entity = climate(lite_hass, await start(coordinator))
    await entity.async_set_temperature(target_temp_low=60, target_temp_high=80)
    assert sent(api)[-1] == {"spCool": 26.5, "spHeat": 15.5}
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(target_temp_low=60, target_temp_high=89)
    # The high side is checked against cool's limits, the low side against heat's,
    # not against the profile's "auto" limits.
    api.profile = [
        {
            **PROFILE[0],
            "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 19},
            "maximumSetPoints": {"heat": 31, "cool": 31, "auto": 26},
        }
    ]
    await coordinator._async_update_data()
    await entity.async_set_temperature(target_temp_low=60, target_temp_high=85)
    assert sent(api)[-1] == {"spCool": 29.5, "spHeat": 15.5}


@pytest.mark.parametrize(
    ("mode", "kwargs"),
    [
        ("cool", {"target_temp_low": 65, "target_temp_high": 75}),
        ("autoHeat", {"temperature": 70}),
        ("vent", {"temperature": 70}),
        ("cool", {"temperature": float("nan")}),
    ],
)
async def test_set_temperature_that_cannot_apply_is_refused(
    lite_hass, api, coordinator, mode, kwargs
):
    api.details = {LIVING: detail(operationMode=mode)}
    entity = climate(lite_hass, await start(coordinator))
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(**kwargs)
    assert api.sent == []


async def test_stored_tokens_are_refreshed_before_use():
    from types import SimpleNamespace
    from unittest.mock import patch

    from custom_components.kumo_cloud import async_setup_entry

    seen = {}

    class Stop(Exception):
        pass

    class API:
        def __init__(self, hass, on_token_update=None):
            self.access_token = None
            self.token_expires_at = None

        async def get_account_info(self):
            seen["expires"] = self.token_expires_at
            raise Stop

    entry = SimpleNamespace(
        data={
            "username": "u", "password": "p", "site_id": "s",
            "access_token": "a", "refresh_token": "r",
        }
    )
    with patch("custom_components.kumo_cloud.KumoCloudAPI", API), pytest.raises(Stop):
        await async_setup_entry(None, entry)
    assert seen["expires"] is not None and seen["expires"] <= datetime.now()


async def test_superseded_command_does_not_hold_the_queue(api, coordinator, fast_sleep):
    """72, 73, 74 while dragging the card: 73 is never reported, and must not
    keep 74 pending after the unit reports 74."""
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0})
    await device.send_command({"spCool": 25.0})
    api.details[LIVING] = detail(spCool=25.0)
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending
    api.details[LIVING] = detail(spCool=26.0)  # changed at the remote afterwards
    await coordinator.async_refresh_device(LIVING)
    assert device.device_data["spCool"] == 26.0


async def test_merged_commands_clear_together(api, coordinator, fast_sleep):
    device = await start(coordinator)
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        await asyncio.gather(
            first,
            device.send_command({"spCool": 25.0, "spHeat": 20.0}),
            device.send_command({"spCool": 24.0}),
        )
    api.details[LIVING] = detail(operationMode="autoCool", spCool=24.0, spHeat=20.0)
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending


async def test_both_callers_cancelled_request_runs_once(api, coordinator, fast_sleep):
    """B rides in A's send; B is cancelled, then A: the request still goes out, once."""
    device = await start(coordinator)
    api.send_gate = first_gate = asyncio.Event()
    earlier = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    a = asyncio.create_task(device.send_command({"spCool": 25.0}))
    b = asyncio.create_task(device.send_command({"spHeat": 15.0}))
    await settle()
    api.send_gate = asyncio.Event()
    first_gate.set()
    async with asyncio.timeout(5):
        await earlier
        while coordinator.pending[LIVING][1].state != "in_flight":
            await asyncio.sleep(0)
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a
    assert device.device_data["spHeat"] == 15.0  # on its way: shown
    api.send_gate.set()
    await device.send_command({"fanSpeed": "low"})  # hours later
    assert sent(api) == [MODE, {"spCool": 25.0, "spHeat": 15.0}, {"fanSpeed": "low"}]


@pytest.mark.usefixtures("no_cover")
async def test_cancelled_owner_shown_while_out_window_from_the_answer(
    api, coordinator, fast_sleep, monkeypatch
):
    """Owner cancelled mid-send: shown while the request is out, then its window
    runs from the answer, and it expires."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.1)
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.create_task(device.send_command({"spCool": 22.0}))
    await _REAL_SLEEP(0.25)  # longer than a window, with the request out
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _REAL_SLEEP(0.3)
    assert device.device_data["spCool"] == 22.0  # still out: no window yet
    api.send_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    assert device.device_data["spCool"] == 22.0  # the readback lags it
    await _REAL_SLEEP(0.3)
    await settle()
    assert device.device_data["spCool"] == 23.5


async def test_window_end_publishes_no_stale_state(
    api, coordinator, fast_sleep, monkeypatch
):
    """Reported only by the read at the window's end: no flash of the old value."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0})
    seen: list[float] = []
    remove = coordinator.async_add_listener(
        lambda: seen.append(device.device_data["spCool"])
    )
    api.details[LIVING] = detail(spCool=22.0)  # the unit has now done it
    await _REAL_SLEEP(0.2)
    await settle()
    remove()
    assert seen and set(seen) == {22.0}


async def test_setpoint_limits_in_celsius(lite_hass, api, coordinator, fast_sleep):
    from homeassistant.util.unit_system import METRIC_SYSTEM

    lite_hass.config.units = METRIC_SYSTEM
    api.details = {LIVING: detail(operationMode="cool")}
    entity = climate(lite_hass, await start(coordinator))
    with pytest.raises(ServiceValidationError, match="Living and Kitchen cool range 16"):
        await entity.async_set_temperature(temperature=15.5)
    await entity.async_set_temperature(temperature=16)
    assert sent(api)[-1]["spCool"] == 16.0


@pytest.mark.usefixtures("no_cover")
async def test_window_runs_from_the_answer_after_a_cancel(
    api, coordinator, fast_sleep, monkeypatch
):
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.3)
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.create_task(device.send_command({"spCool": 22.0}))
    await _REAL_SLEEP(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _REAL_SLEEP(0.3)  # 0.5 after the ask, the request still out
    assert device.device_data["spCool"] == 22.0
    api.send_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    await _REAL_SLEEP(0.15)  # 0.15 after the answer
    assert device.device_data["spCool"] == 22.0
    await _REAL_SLEEP(0.3)
    await settle()
    assert device.device_data["spCool"] == 23.5


async def test_report_cannot_skip_a_command_set_again_by_a_failed_one(
    api, coordinator, fast_sleep
):
    """A (accepted) then B (out, then refused): a report must still show A to clear it."""
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0})
    api.send_gate = asyncio.Event()
    b = asyncio.create_task(device.send_command({"spCool": 25.0}))
    await _REAL_SLEEP(0.01)
    await coordinator.async_refresh_device(LIVING)  # 23.5: shows neither
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]
    api.send_gate.set()
    with pytest.raises(KumoCloudConnectionError):
        async with asyncio.timeout(5):
            await b
    assert device.device_data["spCool"] == 22.0


async def test_no_window_armed_after_shutdown(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.create_task(device.send_command({"spCool": 22.0}))
    await settle()
    await coordinator.async_shutdown()
    api.send_gate.set()
    # The request's last look before the POST: nothing goes out after shutdown.
    with pytest.raises(KumoCloudError, match="shutting down"):
        async with asyncio.timeout(5):
            await task
    assert coordinator._windows == {} and api.sent == []


async def test_unit_gone_during_the_rate_wait_fails_the_call(
    api, coordinator, monkeypatch
):
    """A poll that drops the unit during the wait must not let an empty send succeed."""
    device = await start(coordinator)
    monkeypatch.setattr(coordinator_module, "MIN_SEND_GAP", 1.0)
    coordinator._last_send[LIVING] = coordinator.hass.loop.time()
    task = asyncio.create_task(device.send_command(dict(MANUAL)))
    await _REAL_SLEEP(0.05)  # waiting out the gap
    api.zones = []
    await coordinator._async_update_data()
    with pytest.raises(KumoCloudError, match="dropped from the account"):
        async with asyncio.timeout(5):
            await task
    assert api.sent == []
    assert not coordinator.pending


async def test_failed_send_during_the_window_end_read_reads_once(
    api, coordinator, fast_sleep, monkeypatch
):
    """The window's read is out when a send fails: that must not start a second read."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    polls = api.calls.count("get_zones")
    gate = asyncio.Event()
    api.detail_gates = [gate]
    await _REAL_SLEEP(0.15)  # the window ended; its read waits on the gate
    assert api.calls.count("get_zones") == polls + 1
    api.send_results = [KumoCloudConnectionError("500")]
    with pytest.raises(KumoCloudConnectionError):
        await device.send_command({"spHeat": 17.0})
    await _REAL_SLEEP(0.05)
    gate.set()
    await _REAL_SLEEP(0.2)
    await settle()
    assert api.calls.count("get_zones") == polls + 1
    assert not coordinator.pending


async def test_send_during_the_window_end_read_reads_once(
    api, coordinator, fast_sleep, monkeypatch
):
    """A command accepted while the window's read is out: no second read, own window."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    polls = api.calls.count("get_zones")
    gate = asyncio.Event()
    api.detail_gates = [gate]
    await _REAL_SLEEP(0.15)  # the window ended; its read waits on the gate
    assert api.calls.count("get_zones") == polls + 1
    api.send_gate = asyncio.Event()  # a real send takes a while
    task = asyncio.create_task(device.send_command({"spHeat": 17.0}))
    await _REAL_SLEEP(0.05)
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.3)
    api.send_gate.set()  # accepted while the read is still out
    async with asyncio.timeout(5):
        await task
    gate.set()
    await _REAL_SLEEP(0.05)
    await settle()
    assert api.calls.count("get_zones") == polls + 1
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spHeat": 17.0}]
    assert LIVING in coordinator._windows  # its own window is armed
    assert device.device_data["spHeat"] == 17.0


@pytest.mark.usefixtures("no_cover")
async def test_window_end_drops_its_commands_even_if_the_read_raises(
    api, coordinator, fast_sleep, monkeypatch
):
    """Marked window_over, they would otherwise stay shown with no window left to end."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))

    async def raising_refresh() -> None:
        raise RuntimeError("a listener raised")

    monkeypatch.setattr(coordinator, "async_refresh", raising_refresh)
    await _REAL_SLEEP(0.15)
    await settle()
    assert not coordinator.pending
    assert device.device_data["spCool"] == 23.5


async def test_each_command_has_its_own_window(api, coordinator, fast_sleep, monkeypatch):
    """A command no read shows ends with its own window, while others keep coming.

    The window used to run from the unit's newest command: a fan speed the unit
    ignored stayed shown, with every command behind it, as long as an automation
    kept setting the temperature (Fable reproduced 5 windows and a queue of 9).
    """
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.4)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet"})  # reads go on saying "auto"
    for setpoint in (22.0, 22.5, 23.0):
        await _REAL_SLEEP(0.15)
        api.details[LIVING]["spCool"] = setpoint  # the cloud takes these
        await device.send_command({"spCool": setpoint})
    await _REAL_SLEEP(0.15)  # 0.6 s: past the fan's window, not the last command's
    await settle()
    assert device.device_data["fanSpeed"] == "auto"
    assert device.device_data["spCool"] == 23.0
    await _REAL_SLEEP(0.6)
    await settle()
    assert not coordinator.pending


async def test_windows_ending_together_end_with_one_read(
    api, coordinator, fast_sleep, monkeypatch
):
    """A mode change and the setpoints a gap later: one read at the window's end."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.3)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.3)
    device = await start(coordinator)
    await device.send_command({"operationMode": "cool"})
    await _REAL_SLEEP(0.12)  # the send gap, scaled down
    await device.send_command({"spCool": 22.0})
    polls = api.calls.count("get_zones")
    await _REAL_SLEEP(1.2)
    await settle()
    assert not coordinator.pending
    assert api.calls.count("get_zones") == polls + 1


@pytest.mark.usefixtures("no_cover")
async def test_a_later_command_keeps_its_own_window(
    api, coordinator, fast_sleep, monkeypatch
):
    """When the oldest window ends, a command accepted later stays shown."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 1.2)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.03)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet"})  # never reported
    await _REAL_SLEEP(0.6)
    await device.send_command({"spHeat": 17.0})  # never reported either
    await _REAL_SLEEP(0.78)  # 1.38: the fan's window is over, not this one
    await settle()
    assert device.device_data["fanSpeed"] == "auto"
    assert device.device_data["spHeat"] == 17.0
    await _REAL_SLEEP(0.9)  # 2.28: both over
    await settle()
    assert not coordinator.pending
    assert device.device_data["spHeat"] == 20


async def test_window_end_read_clears_the_commands_behind(
    api, coordinator, fast_sleep, monkeypatch
):
    """The read that ends a window also clears the later commands it shows."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.4)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet"})  # never reported
    await _REAL_SLEEP(0.3)
    api.details[LIVING]["spCool"] = 22.0  # the cloud takes this one
    await device.send_command({"spCool": 22.0})
    polls = api.calls.count("get_zones")
    await _REAL_SLEEP(0.15)  # 0.45: the fan's window has ended
    await settle()
    assert not coordinator.pending
    assert api.calls.count("get_zones") == polls + 1
    await _REAL_SLEEP(0.4)  # past the spCool command's own window
    await settle()
    assert api.calls.count("get_zones") == polls + 1  # no second read


async def test_clearing_the_oldest_command_re_times_the_window(
    api, coordinator, fast_sleep, monkeypatch
):
    """A, B, C accepted 8 s apart (scaled); a read shows A: B and C end with one read.

    The timer stayed armed for A: it then ended B's window 8 s early and left C
    for a second read.
    """
    # Windows end at 1.6, 2.0 and 2.4. Armed for B (2.0), the slack takes C
    # too; still armed for A (1.6), it takes B but not C. 0.2 each side.
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 1.6)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.6)
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0})
    await _REAL_SLEEP(0.4)
    await device.send_command({"fanSpeed": "quiet"})  # never reported
    await _REAL_SLEEP(0.4)
    await device.send_command({"spHeat": 17.0})  # never reported
    await _REAL_SLEEP(0.2)
    api.details[LIVING]["spCool"] = 22.0
    await coordinator.async_refresh_device(LIVING)  # shows A, at 1.0
    assert [c.commands for c in coordinator.pending[LIVING]] == [
        {"fanSpeed": "quiet"},
        {"spHeat": 17.0},
    ]
    polls = api.calls.count("get_zones")
    await _REAL_SLEEP(2.2)
    await settle()
    assert not coordinator.pending
    assert api.calls.count("get_zones") == polls + 1


async def test_ended_command_goes_with_the_read_that_clears_the_one_behind(
    api, coordinator, fast_sleep, monkeypatch
):
    """A sets the fan and 22, B sets 25: the entity never goes back to 22.

    A's window read shows B. Clearing B while A stayed until the window's end
    showed A's 22 again for a moment.
    """
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.4)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet", "spCool": 22.0})  # fan never reported
    await _REAL_SLEEP(0.2)
    api.details[LIVING]["spCool"] = 25.0
    await device.send_command({"spCool": 25.0})
    seen: list[float] = []
    coordinator.async_add_listener(lambda: seen.append(device.device_data["spCool"]))
    await _REAL_SLEEP(0.3)  # past A's window, before B's
    await settle()
    assert not coordinator.pending
    assert seen and 22.0 not in seen, seen


async def test_a_read_started_before_a_command_cannot_clear_it(
    api, coordinator, fast_sleep
):
    """A slow read that left before B was accepted may happen to show B's value."""
    api.details[LIVING] = detail(spCool=22.0)
    device = await start(coordinator)
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow = asyncio.create_task(coordinator.async_refresh_device(LIVING))
    await _REAL_SLEEP(0.02)  # out, holding 22
    api.details[LIVING] = KumoCloudConnectionError("HTTP error: 500")  # readbacks fail
    await device.send_command({"spCool": 22.0})
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 22.0}]
    gate.set()
    async with asyncio.timeout(5):
        await slow
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 22.0}]
    api.details[LIVING] = detail(spCool=22.0)
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending


async def test_a_read_out_when_the_window_ends_cannot_drop_the_command(
    api, coordinator, fast_sleep, monkeypatch
):
    """A readback holding the old 23.5 returns during the window's own read, which shows 22."""
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.3)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"spCool": 22.0})  # the cloud still reports 23.5
    await _REAL_SLEEP(0.2)
    old, window = asyncio.Event(), asyncio.Event()
    api.detail_gates = [old, window]
    readback = asyncio.create_task(coordinator.async_refresh_device(LIVING))
    await _REAL_SLEEP(0.02)  # out, holding 23.5
    api.details[LIVING] = detail(spCool=22.0)  # the cloud takes it
    seen: list[float] = []
    coordinator.async_add_listener(lambda: seen.append(device.device_data["spCool"]))
    await _REAL_SLEEP(0.2)  # the window ended; its read is out, holding 22
    old.set()
    async with asyncio.timeout(5):
        await readback
    assert device.device_data["spCool"] == 22.0
    window.set()
    await _REAL_SLEEP(0.05)
    await settle()
    assert not coordinator.pending
    assert 23.5 not in seen, seen


# --- what set_temperature sends along --------------------------------------------


async def test_cool_setpoint_carries_the_heat_setpoint(lite_hass, api, coordinator, fast_sleep):
    """The other setpoint goes along, so the cloud keeps it."""
    api.details = {LIVING: detail(operationMode="cool")}
    entity = climate(lite_hass, await start(coordinator))
    await entity.async_set_temperature(temperature=72)
    assert sent(api) == [{"spCool": 22.5, "spHeat": 20}]


async def test_heat_setpoint_carries_the_cool_setpoint(lite_hass, api, coordinator, fast_sleep):
    api.details = {LIVING: detail(operationMode="heat")}
    entity = climate(lite_hass, await start(coordinator))
    await entity.async_set_temperature(temperature=66)
    assert sent(api) == [{"spHeat": 18.5, "spCool": 23.5}]


async def test_bare_mode_switch_carries_both_setpoints(lite_hass, api, coordinator, fast_sleep):
    """set_temperature with only hvac_mode: the mode and the setpoints the unit holds."""
    entity = climate(lite_hass, await start(coordinator))  # autoHeat, 20 / 23.5
    await entity.async_set_temperature(hvac_mode=HVACMode.COOL)
    assert sent(api) == [{"operationMode": "cool", "spCool": 23.5, "spHeat": 20}]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"target_temp_low": 60}, {"spHeat": 15.5, "spCool": 23.5}),
        ({"target_temp_high": 80}, {"spCool": 26.5, "spHeat": 20}),
    ],
)
async def test_heat_cool_carries_the_side_not_given(
    lite_hass, api, coordinator, fast_sleep, kwargs, expected
):
    entity = climate(lite_hass, await start(coordinator))  # autoHeat, 20 / 23.5
    await entity.async_set_temperature(**kwargs)
    assert sent(api) == [expected]


async def test_a_setpoint_the_unit_does_not_hold_is_not_sent(
    lite_hass, api, coordinator, fast_sleep
):
    api.details = {LIVING: detail(operationMode="cool", spHeat=None)}
    entity = climate(lite_hass, await start(coordinator))
    await entity.async_set_temperature(temperature=72)
    assert sent(api) == [{"spCool": 22.5}]


@pytest.mark.parametrize("kwargs", [{}, {"hvac_mode": HVACMode.HEAT_COOL}])
async def test_heat_cool_with_neither_side_given_sends_both_held_setpoints(
    lite_hass, api, coordinator, fast_sleep, kwargs
):
    """As 1.4.2 does: in heat_cool the held setpoints go out even with nothing new."""
    entity = climate(lite_hass, await start(coordinator))  # autoHeat, 20 / 23.5
    await entity.async_set_temperature(**kwargs)
    assert sent(api) == [{"spCool": 23.5, "spHeat": 20}]


@pytest.mark.parametrize("kwargs", [{}, {"hvac_mode": HVACMode.COOL}])
async def test_set_temperature_with_nothing_to_change_sends_nothing(
    lite_hass, api, coordinator, fast_sleep, kwargs
):
    """No temperature and no new mode: the held setpoints are not sent on their own."""
    api.details = {LIVING: detail(operationMode="cool")}
    entity = climate(lite_hass, await start(coordinator))
    await entity.async_set_temperature(**kwargs)
    assert api.sent == []


# --- a command whose window has ended, while its read is out ---------------------


async def test_ended_command_arms_no_window_while_its_read_is_out(
    api, coordinator, fast_sleep, monkeypatch
):
    """Its read is out: a failed send meanwhile must leave no timer armed for it.

    Armed for it again, the timer fired at once, found nothing to end and armed
    itself again, for as long as the read was out.
    """
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.05)
    device = await start(coordinator)
    await device.send_command(dict(MANUAL))
    gate = asyncio.Event()
    api.detail_gates = [gate]
    await _REAL_SLEEP(0.15)  # the window ended; its read waits on the gate
    assert LIVING not in coordinator._windows
    api.send_results = [KumoCloudConnectionError("500")]
    with pytest.raises(KumoCloudConnectionError):
        async with asyncio.timeout(5):
            await device.send_command({"spHeat": 17.0})
    assert [c.commands for c in coordinator.pending[LIVING]] == [MANUAL]
    assert LIVING not in coordinator._windows
    await _REAL_SLEEP(0.05)
    assert LIVING not in coordinator._windows
    gate.set()
    await _REAL_SLEEP(0.05)
    await settle()
    assert not coordinator.pending


async def test_a_later_window_does_not_end_an_ended_command_again(
    api, coordinator, fast_sleep, monkeypatch
):
    """A's window ended at 0.4 and its read is out; B's ends at 0.7.

    A refused send in between arms the timer again, for B. A readback started
    then may drop A (it started after A's window ended) but not B. Ending A a
    second time with B moved A's end to 0.7, and the readback could no longer
    drop it.
    """
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.4)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet"})  # A, never reported
    await _REAL_SLEEP(0.3)
    await device.send_command({"spHeat": 17.0})  # B, never reported
    gates = [asyncio.Event() for _ in range(3)]
    api.detail_gates = list(gates)
    async with asyncio.timeout(5):
        while api.detail_requests < 4:  # A's window read is out, on the first gate
            await _REAL_SLEEP(0.01)
    a, b = coordinator.pending[LIVING]
    assert a.window_over_at is not None and b.window_over_at is None
    api.send_results = [KumoCloudConnectionError("500")]
    with pytest.raises(KumoCloudConnectionError):
        async with asyncio.timeout(5):
            await device.send_command({"spCool": 25.0})
    readback = asyncio.create_task(coordinator.async_refresh_device(LIVING))
    async with asyncio.timeout(5):
        while api.detail_requests < 5:  # the readback is out, on the second gate
            await _REAL_SLEEP(0)
    # Still armed for B: the readback started before B's window ended.
    assert LIVING in coordinator._windows and b.window_over_at is None
    async with asyncio.timeout(5):
        while b.window_over_at is None:  # B's timer has run
            await _REAL_SLEEP(0.01)
    assert coordinator.pending[LIVING] == [a, b]
    gates[1].set()
    async with asyncio.timeout(5):
        await readback
    assert coordinator.pending[LIVING] == [b]
    for gate in gates:
        gate.set()
    async with asyncio.timeout(5):
        while coordinator.pending:
            await _REAL_SLEEP(0.01)


async def test_a_command_queued_during_a_window_end_read_arms_the_next_window(
    api, coordinator, fast_sleep, monkeypatch
):
    """A's window ended and its read is out; B's window still runs.

    Ending A's window leaves no timer armed while its read is out. A command
    queued meanwhile arms it for B, before that command is sent: B's window
    then ends on time even while the send and A's read both hang.
    """
    monkeypatch.setattr(coordinator_module, "PENDING_WINDOW", 0.4)
    monkeypatch.setattr(coordinator_module, "WINDOW_SLACK", 0.01)
    device = await start(coordinator)
    await device.send_command({"fanSpeed": "quiet"})  # A, never reported
    await _REAL_SLEEP(0.3)
    await device.send_command({"spHeat": 17.0})  # B, never reported
    gate = asyncio.Event()
    api.detail_gates = [gate]
    async with asyncio.timeout(5):
        while api.detail_requests < 4:  # A's window read is out, on the gate
            await _REAL_SLEEP(0.01)
    a, b = coordinator.pending[LIVING]
    assert a.window_over_at is not None and b.window_over_at is None
    assert LIVING not in coordinator._windows
    api.send_gate = asyncio.Event()  # the send hangs too
    task = asyncio.create_task(device.send_command({"spCool": 25.0}))
    await settle()
    assert api.sent[-1][1] == {"spHeat": 17.0}  # not sent yet
    assert LIVING in coordinator._windows
    async with asyncio.timeout(5):
        while b.window_over_at is None:  # B's timer has run
            await _REAL_SLEEP(0.01)
    gate.set()
    api.send_gate.set()
    async with asyncio.timeout(5):
        await task
        while coordinator.pending:
            await _REAL_SLEEP(0.01)


# --- a cancelled sender whose request carried another caller's newer value -------


async def batch_out(api, coordinator, device, first: dict, second: dict):
    """Two calls in one request that is out and held: returns their tasks, first owns it."""
    api.send_gate = first_gate = asyncio.Event()
    earlier = asyncio.create_task(device.send_command({"spHeat": 18.0}))
    await settle()
    a = asyncio.create_task(device.send_command(first))
    b = asyncio.create_task(device.send_command(second))
    await settle()
    api.send_gate = asyncio.Event()  # holds the next send, A's batch
    first_gate.set()
    async with asyncio.timeout(5):
        await earlier
        while coordinator.pending[LIVING][-1].state != "in_flight":
            await asyncio.sleep(0)
    assert [c.state for c in coordinator.pending[LIVING]] == ["sent", "in_flight", "in_flight"]
    return a, b


async def test_cancelled_senders_request_carries_the_newer_value(
    api, coordinator, fast_sleep
):
    """A sets 22, B sets 24, one request carries 24; A, then B, is cancelled.

    The request goes out once with 24, both commands are accepted, and the
    entity shows 24, the value that went out.
    """
    device = await start(coordinator)
    a, b = await batch_out(api, coordinator, device, {"spCool": 22.0}, {"spCool": 24.0})
    a.cancel()
    b.cancel()
    for task in (a, b):
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await task
    api.send_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    assert sent(api) == [{"spHeat": 18.0}, {"spCool": 24.0}]
    assert device.device_data["spCool"] == 24.0
    api.details[LIVING] = detail(spCool=24.0, spHeat=18.0)  # the request did arrive
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending
    assert device.device_data["spCool"] == 24.0


async def test_cancelled_owner_and_its_rider_share_one_request(
    api, coordinator, fast_sleep
):
    """A sets the fan and 22, B sets 24; A is cancelled: one request, fan and 24.

    A is judged on the fan only, B's 24 being the newer command for spCool, and
    a later 22 from the cloud never clears B.
    """
    device = await start(coordinator)
    a, b = await batch_out(
        api, coordinator, device, {"fanSpeed": "quiet", "spCool": 22.0}, {"spCool": 24.0}
    )
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    assert device.device_data["spCool"] == 24.0
    api.send_gate.set()
    async with asyncio.timeout(5):
        await b
    assert sent(api) == [{"spHeat": 18.0}, {"fanSpeed": "quiet", "spCool": 24.0}]
    assert [c.commands for c in coordinator.pending[LIVING]] == [
        {"spHeat": 18.0},
        {"fanSpeed": "quiet", "spCool": 22.0},
        {"spCool": 24.0},
    ]
    api.details[LIVING] = detail(spCool=22.0, spHeat=18.0, fanSpeed="quiet")
    await coordinator.async_refresh_device(LIVING)  # shows the fan, and a 22 nobody holds to
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 24.0}]
    assert device.device_data["spCool"] == 24.0
    api.details[LIVING] = detail(spCool=24.0, spHeat=18.0, fanSpeed="quiet")
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending


async def test_cancelled_rider_still_goes_with_the_request(
    api, coordinator, fast_sleep
):
    """B (fan) is cancelled, then A (22): both were on their way, both go, once."""
    device = await start(coordinator)
    a, b = await batch_out(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await b
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    assert device.device_data["fanSpeed"] == "quiet"
    api.send_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    assert sent(api) == [{"spHeat": 18.0}, {"spCool": 22.0, "fanSpeed": "quiet"}]


# --- copied values resolved when the request is built (Joe's point 1) -----------


async def test_rejected_setpoint_is_not_carried_by_the_mode_behind_it(
    lite_hass, api, coordinator, fast_sleep
):
    """A asks 24 and is refused; B, a mode set while A was out, keeps the 19 the
    unit holds, not A's 24 copied from the screen."""
    api.details = {LIVING: detail(operationMode="heat", spHeat=19.0)}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"spHeat": 24.0}))
    await settle()
    b = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT))
    await settle()
    api.send_results = [KumoCloudConnectionError("refused")]
    api.send_gate.set()
    async with asyncio.timeout(5):
        with pytest.raises(KumoCloudConnectionError):
            await a
        await b
    assert sent(api) == [
        {"spHeat": 24.0},
        {"operationMode": "heat", "spHeat": 19.0, "spCool": 23.5},
    ]
    # A reconnect would put back what was sent, not the refused 24.
    known = coordinator._guards[LIVING].known
    assert (known["spHeat"], known["spCool"], known["mode"]) == (19.0, 23.5, "heat")


async def test_accepted_setpoint_is_carried_by_the_mode_behind_it(
    lite_hass, api, coordinator, fast_sleep
):
    api.details = {LIVING: detail(operationMode="heat", spHeat=19.0)}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"spHeat": 24.0}))
    await settle()
    b = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT))
    await settle()
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(a, b)
    assert sent(api)[-1] == {"operationMode": "heat", "spHeat": 24.0, "spCool": 23.5}


@pytest.mark.parametrize("mode_first", [True, False])
async def test_explicit_setpoint_beats_a_preserved_one_in_the_same_request(
    lite_hass, api, coordinator, fast_sleep, mode_first
):
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    earlier = asyncio.create_task(device.send_command({"fanSpeed": "low"}))
    await settle()
    calls = [
        lambda: entity.async_set_hvac_mode(HVACMode.COOL),
        lambda: device.send_command({"spCool": 22.0}),
    ]
    if not mode_first:
        calls.reverse()
    tasks = []
    for call in calls:
        tasks.append(asyncio.create_task(call()))
        await settle()
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(earlier, *tasks)
    assert sent(api)[-1] == {"operationMode": "cool", "spCool": 22.0, "spHeat": 20}


async def test_refused_mode_is_carried_by_the_set_temperature_behind_it(
    lite_hass, api, coordinator, fast_sleep
):
    """set_hvac_mode(heat_cool) is out and refused; set_temperature(hvac_mode=
    heat_cool) behind it must carry the mode, not drop it as already set."""
    api.details = {LIVING: detail(operationMode="cool")}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT_COOL))
    await settle()
    b = asyncio.create_task(
        entity.async_set_temperature(
            hvac_mode=HVACMode.HEAT_COOL, target_temp_low=66, target_temp_high=74
        )
    )
    await settle()
    api.send_results = [KumoCloudConnectionError("refused")]
    api.send_gate.set()
    async with asyncio.timeout(5):
        with pytest.raises(KumoCloudConnectionError):
            await a
        await b
    assert sent(api)[-1]["operationMode"] == "auto"


async def test_values_read_for_preserved_keys_are_the_commands_own(
    lite_hass, api, coordinator, fast_sleep
):
    """What goes out for a preserved key is shown and cleared as the command's
    own value; the reconnect guard learns only the explicit mode at the call."""
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    earlier = asyncio.create_task(device.send_command({"fanSpeed": "low"}))
    await settle()
    task = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.COOL))
    await settle()
    assert coordinator.pending[LIVING][-1].commands == {"operationMode": "cool"}
    assert coordinator._guards[LIVING].known["mode"] == "cool"
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(earlier, task)
    assert coordinator.pending[LIVING][-1].commands == {
        "operationMode": "cool",
        "spCool": 23.5,
        "spHeat": 20,
    }
    known = coordinator._guards[LIVING].known
    assert (known["spHeat"], known["spCool"]) == (20, 23.5)


async def test_nothing_to_send_makes_no_request(lite_hass, api, coordinator, fast_sleep):
    """heat_cool with neither side given, on a unit that holds no setpoints."""
    api.details = {LIVING: detail(spHeat=None, spCool=None)}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT_COOL)
    assert api.sent == []
    assert LIVING not in coordinator._last_send
    assert not coordinator.pending.get(LIVING)


# --- a request runs to its end whatever happens to its caller (Joe's point 2) ----


async def answer_held(api, coordinator, device, first: dict, second: dict):
    """A owns a request carrying B's command too; the cloud has it, the answer is held."""
    a, b = await batch_out(api, coordinator, device, first, second)
    api.response_gate = asyncio.Event()
    api.send_gate.set()
    async with asyncio.timeout(5):
        while len(api.sent) < 2:
            await asyncio.sleep(0)
    return a, b


async def test_owner_cancelled_after_the_cloud_took_the_request(
    api, coordinator, fast_sleep
):
    """The cloud takes the request, the owner is cancelled, then the answer
    comes: one request, the rider succeeds, one readback, nothing sent again."""
    device = await start(coordinator)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    reads = api.detail_requests
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    api.response_gate.set()
    async with asyncio.timeout(5):
        await b
    assert api.detail_requests == reads + 1  # the readback, once
    assert [c.state for c in coordinator.pending[LIVING]][-2:] == ["sent", "sent"]
    api.response_gate = None
    await device.send_command({"spHeat": 19.0})
    assert sent(api) == [
        {"spHeat": 18.0},
        {"spCool": 22.0, "fanSpeed": "quiet"},
        {"spHeat": 19.0},
    ]


async def test_owner_cancelled_then_the_request_fails(api, coordinator, fast_sleep):
    device = await start(coordinator)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    api.send_results = [KumoCloudConnectionError("down")]
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    api.response_gate.set()
    with pytest.raises(KumoCloudConnectionError):
        async with asyncio.timeout(5):
            await b
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spHeat": 18.0}]
    api.response_gate = None
    await device.send_command({"spHeat": 19.0})
    assert len(api.sent) == 3


async def test_every_caller_cancelled_the_request_still_ends(api, coordinator, fast_sleep):
    device = await start(coordinator)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    reads = api.detail_requests
    for task in (a, b):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await task
    api.response_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    assert [c.state for c in coordinator.pending[LIVING]][-2:] == ["sent", "sent"]
    assert api.detail_requests == reads + 1
    assert len(api.sent) == 2


async def test_next_request_waits_for_the_one_still_out(api, coordinator, fast_sleep):
    """After a cancelled owner, the next request waits for the one out, and then
    for the gap. Not for the read after it: a stalled one kept `off` waiting."""
    device = await start(coordinator)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    readback = asyncio.Event()
    api.detail_gates = [readback]
    reads = api.detail_requests
    early = asyncio.create_task(device.send_command({"spHeat": 18.5}))
    await settle()
    assert len(api.sent) == 2  # the request is still out
    early.cancel()
    api.response_gate.set()
    api.response_gate = None
    async with asyncio.timeout(5):
        while api.detail_requests == reads:  # the readback is out, and held
            await asyncio.sleep(0)
    fast_sleep.clear()
    c = asyncio.create_task(device.send_command({"spHeat": 19.0}))
    await settle()
    assert sent(api)[-1] == {"spHeat": 19.0}  # though the read is still out
    readback.set()
    async with asyncio.timeout(5):
        await asyncio.gather(b, c)
    assert len(api.sent) == 3
    assert any(3.0 < delay <= 5.0 for delay in fast_sleep)  # the gap after it


async def test_rider_cancelled_while_waiting_for_its_request(
    api, coordinator, fast_sleep
):
    """The owner is cancelled; the rider takes the lock and waits for the
    request carrying its command; it is cancelled there too: it raises, does
    not hang, and the request ends once with nothing sent again."""
    device = await start(coordinator)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await a
    await settle()
    assert coordinator._send_locks[LIVING].locked()  # B holds it, waiting on the delivery
    assert not b.done()
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await b
    reads = api.detail_requests
    api.response_gate.set()
    async with asyncio.timeout(5):
        while coordinator._deliveries:
            await asyncio.sleep(0)
    assert len(api.sent) == 2
    assert [c.state for c in coordinator.pending[LIVING]][-2:] == ["sent", "sent"]
    assert api.detail_requests == reads + 1


async def test_request_cut_off_is_uncertain_and_never_sent_again(
    lite_hass, api, coordinator, fast_sleep
):
    """The request's own task is cancelled (unload) with the answer held."""
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    a, b = await answer_held(api, coordinator, device, {"spCool": 22.0}, {"fanSpeed": "quiet"})
    coordinator._deliveries[LIVING].cancel()
    for task in (a, b):
        with pytest.raises(KumoCloudError, match="cut off"):
            async with asyncio.timeout(5):
                await task
    cut = coordinator.pending[LIVING][-2:]
    assert [(c.state, c.uncertain) for c in cut] == [("sent", True), ("sent", True)]
    assert device.device_data["spCool"] == 22.0  # shown until a read or the window
    api.response_gate = None
    await entity.async_set_hvac_mode(HVACMode.COOL)
    assert sent(api)[-1]["spCool"] == 23.5  # what the unit reported, not the 22
    assert len(api.sent) == 3


async def test_unexpected_error_after_the_answer_leaves_nothing_in_flight(
    api, coordinator, fast_sleep, monkeypatch
):
    device = await start(coordinator)

    def boom(self, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(coordinator_module.PendingCommand, "accept", boom)
    with pytest.raises(RuntimeError):
        async with asyncio.timeout(5):
            await device.send_command({"spCool": 22.0})
    assert not coordinator.pending.get(LIVING)
    assert device.device_data["spCool"] == 23.5


async def test_no_request_after_shutdown(api, coordinator, fast_sleep):
    device = await start(coordinator)
    await coordinator.async_shutdown()
    with pytest.raises(KumoCloudError, match="shutting down"):
        await device.send_command({"spCool": 22.0})
    assert api.sent == []
    assert not coordinator.pending.get(LIVING)


@pytest.mark.parametrize("refused", [False, True])
async def test_mode_waiting_to_go_out_does_not_drop_an_explicit_mode(
    lite_hass, api, coordinator, fast_sleep, refused
):
    """In cool, A (switch to heat) is out; B asks set_temperature(hvac_mode=cool).

    The cloud's accepted mode is still cool, but B must still send cool: if A
    is accepted, the unit would otherwise stay in heat while B reports success.
    """
    api.details = {LIVING: detail(operationMode="cool")}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT))
    await settle()
    b = asyncio.create_task(
        entity.async_set_temperature(hvac_mode=HVACMode.COOL, temperature=72)
    )
    await settle()
    if refused:
        api.send_results = [KumoCloudConnectionError("refused")]
    api.send_gate.set()
    async with asyncio.timeout(5):
        if refused:
            with pytest.raises(KumoCloudConnectionError):
                await a
        else:
            await a
        await b
    assert sent(api)[-1]["operationMode"] == "cool"


async def test_mode_already_held_and_shown_is_not_sent_again(
    lite_hass, api, coordinator, fast_sleep
):
    api.details = {LIVING: detail(operationMode="cool")}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    await entity.async_set_temperature(hvac_mode=HVACMode.COOL, temperature=72)
    assert "operationMode" not in sent(api)[-1]


async def test_window_that_cannot_be_armed_fails_the_batch(
    api, coordinator, fast_sleep, monkeypatch
):
    """The cloud accepted the request but its window cannot be armed: callers
    raise and nothing is left shown without a window."""
    device = await start(coordinator)
    real = coordinator._reschedule_window
    armed = []

    def reschedule(serial):
        if any(c.state == "sent" for c in coordinator.pending.get(serial, [])) and not armed:
            armed.append(serial)
            raise RuntimeError("timer")
        real(serial)

    monkeypatch.setattr(coordinator, "_reschedule_window", reschedule)
    with pytest.raises(RuntimeError, match="timer"):
        async with asyncio.timeout(5):
            await device.send_command({"spCool": 22.0})
    assert not coordinator.pending.get(LIVING)
    assert device.device_data["spCool"] == 23.5


async def test_shutdown_before_the_request_task_starts(api, coordinator, fast_sleep, monkeypatch):
    """Shutdown begins after the request's task is created, before it runs."""
    device = await start(coordinator)

    def start_late(coro, name):
        coordinator._shut_down = True
        return asyncio.get_running_loop().create_task(coro, name=name)

    monkeypatch.setattr(coordinator, "_start_task", start_late)
    with pytest.raises(KumoCloudError, match="shutting down"):
        async with asyncio.timeout(5):
            await device.send_command({"spCool": 22.0})
    assert api.sent == []
    assert LIVING not in coordinator._last_send
    assert not coordinator.pending.get(LIVING)


async def test_request_task_that_cannot_start_fails_the_batch(
    api, coordinator, fast_sleep, monkeypatch
):
    device = await start(coordinator)

    def no_start(coro, name):
        raise RuntimeError("no task")

    monkeypatch.setattr(coordinator, "_start_task", no_start)
    with pytest.raises(RuntimeError, match="no task"):
        await device.send_command({"spCool": 22.0})
    assert api.sent == []
    assert not coordinator.pending.get(LIVING)


@pytest.mark.parametrize("power", [1, 0])
async def test_turn_on_does_not_undo_a_mode_change_still_out(
    lite_hass, api, coordinator, fast_sleep, power
):
    """set_hvac_mode(heat) is out; turn_on must not send the accepted mode over it."""
    api.details = {LIVING: detail(operationMode="cool", power=power)}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT))
    await settle()
    b = asyncio.create_task(entity.async_turn_on())
    await settle()
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(a, b)
    assert sent(api)[-1]["operationMode"] == "heat"


async def test_lagging_read_does_not_clear_an_accepted_command_behind_a_cut_off_one(
    api, coordinator, fast_sleep
):
    """24 accepted, 26 cut off, a lagging read shows 19: 24 stays the accepted
    value, not 19."""
    device = await start(coordinator)
    api.details[LIVING] = detail(spHeat=19.0)  # the readback lags: 24 stays pending
    await device.send_command({"spHeat": 24.0})
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spHeat": 24.0}]
    await cut_off_after_pending(api, coordinator, device, {"spHeat": 26.0})
    api.details[LIVING] = detail(spHeat=19.0)
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.accepted_state(LIVING)["spHeat"] == 24.0
    api.details[LIVING] = detail(spHeat=26.0)  # the cut-off request did arrive
    await coordinator.async_refresh_device(LIVING)
    assert not coordinator.pending.get(LIVING)


async def cut_off_after_pending(api, coordinator, device, cut: dict):
    api.response_gate = asyncio.Event()
    posts = len(api.sent)
    task = asyncio.create_task(device.send_command(cut))
    async with asyncio.timeout(5):
        # Out to the cloud, its answer not yet in: one cancelled before the POST was
        # not cut off, and is refused (test_shutdown_ends_the_request_still_waiting...).
        while len(api.sent) == posts:
            await asyncio.sleep(0)
    coordinator._deliveries[LIVING].cancel()
    with pytest.raises(KumoCloudError, match="cut off"):
        async with asyncio.timeout(5):
            await task
    api.response_gate = None


async def test_no_retry_after_a_401_once_shutdown_began(api, coordinator, fast_sleep, monkeypatch):
    device = await start(coordinator)
    api.send_results = [KumoCloudAuthError("expired")]

    async def reauth():
        coordinator._shut_down = True

    monkeypatch.setattr(coordinator, "_reauthenticate", reauth)
    with pytest.raises(KumoCloudError, match="shutting down"):
        async with asyncio.timeout(5):
            await device.send_command({"spCool": 22.0})
    assert len(api.sent) == 1  # the refused first try only
    assert not coordinator.pending.get(LIVING)


async def test_set_temperature_carries_mode_when_queued_mode_is_cancelled(
    lite_hass, api, coordinator, fast_sleep
):
    """A mode command still waiting may be dropped with its cancelled caller; a
    set_temperature with that same mode queued behind it must carry the mode."""
    api.details = {LIVING: detail(operationMode="cool")}
    device = await start(coordinator)
    entity = climate(lite_hass, device)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.HEAT))
    await settle()
    b = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.COOL))
    await settle()
    c = asyncio.create_task(
        entity.async_set_temperature(hvac_mode=HVACMode.COOL, temperature=72)
    )
    await settle()
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(a, c)
    assert sent(api)[-1].get("operationMode") == "cool"


async def test_cancelled_queued_command_leaves_the_guard(api, coordinator, fast_sleep):
    """A command dropped with its caller before it went out is not what the unit
    is meant to be in: the reconnect guard forgets it."""
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"fanSpeed": "low"}))
    await settle()
    b = asyncio.create_task(device.send_command({"spHeat": 27.0, "operationMode": "heat"}))
    await settle()
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    # Checked before any read: a report would also replace the values.
    known = coordinator._guards[LIVING].known
    assert known["spHeat"] == 20 and known["mode"] == "auto"
    api.send_gate.set()
    async with asyncio.timeout(5):
        await a


async def test_refused_command_puts_the_guard_back(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_results = [KumoCloudConnectionError("refused")]
    with pytest.raises(KumoCloudConnectionError):
        await device.send_command({"spHeat": 27.0, "operationMode": "heat"})
    known = coordinator._guards[LIVING].known
    assert known["spHeat"] == 20 and known["mode"] == "auto"


async def test_refused_command_keeps_a_newer_queued_value_in_the_guard(
    api, coordinator, fast_sleep
):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"spHeat": 27.0}))
    await settle()
    b = asyncio.create_task(device.send_command({"spHeat": 25.0}))
    await settle()
    api.send_results = [KumoCloudConnectionError("refused")]
    api.send_gate.set()
    with pytest.raises(KumoCloudConnectionError):
        await a
    assert coordinator._guards[LIVING].known["spHeat"] == 25.0
    async with asyncio.timeout(5):
        await b
    assert coordinator._guards[LIVING].known["spHeat"] == 25.0


async def test_both_refused_puts_the_guard_back(api, coordinator, fast_sleep):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"spHeat": 27.0}))
    await settle()
    b = asyncio.create_task(device.send_command({"spHeat": 25.0}))
    await settle()
    api.send_results = [KumoCloudConnectionError("r1"), KumoCloudConnectionError("r2")]
    api.send_gate.set()
    for task in (a, b):
        with pytest.raises(KumoCloudConnectionError):
            async with asyncio.timeout(5):
                await task
    assert coordinator._guards[LIVING].known["spHeat"] == 20


async def test_cancelled_newer_command_puts_the_waiting_ones_value_back_in_the_guard(
    api, coordinator, fast_sleep
):
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    a = asyncio.create_task(device.send_command({"fanSpeed": "low"}))
    await settle()
    b = asyncio.create_task(device.send_command({"spHeat": 25.0}))
    await settle()
    c = asyncio.create_task(device.send_command({"spHeat": 27.0}))
    await settle()
    c.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c
    assert coordinator._guards[LIVING].known["spHeat"] == 25.0
    api.send_gate.set()
    async with asyncio.timeout(5):
        await asyncio.gather(a, b)


async def test_shutdown_ends_the_request_still_waiting_to_go_out(api, coordinator, fast_sleep):
    """No request's task is left behind by a shutdown, and none goes out after it."""
    device = await start(coordinator)
    api.send_gate = asyncio.Event()
    task = asyncio.create_task(device.send_command({"spCool": 22.0}))
    await settle()
    delivery = coordinator._deliveries[LIVING]
    await coordinator.async_shutdown()
    assert delivery.done()
    with pytest.raises(KumoCloudError, match="shutting down"):
        async with asyncio.timeout(5):
            await task
    assert api.sent == [] and not coordinator.pending.get(LIVING)

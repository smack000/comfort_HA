"""KumoCloudDevice.send_command: ordering, failures, cancellation."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.kumo_cloud.api import KumoCloudConnectionError
from custom_components.kumo_cloud.coordinator import KumoCloudDevice

from .conftest import LIVING

MODE = {"operationMode": "auto", "spCool": 24.5, "spHeat": 21.5}
SCHEDULE = {"spCool": 23.5, "spHeat": 20.0}
MANUAL = {"spCool": 22.0, "spHeat": 18.0}


async def start(coordinator) -> KumoCloudDevice:
    coordinator.data = await coordinator._async_update_data()
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_scheduler_pattern_mode_then_setpoints(api, coordinator, fast_sleep):
    """Replays Austin 2026-11-28 19:00:00: set_hvac_mode, then set_temperature 5 ms later.

    Log: 19:00:00.286 Sent {'operationMode': 'auto', 'spCool': 24.5, 'spHeat': 21.5}
         19:00:01.286 Rate limiting ...: waiting 3.7s before next command
         19:00:05.087 Sent {'spCool': 23.5, 'spHeat': 20.0}
    """
    device = await start(coordinator)
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    await device.send_command(dict(SCHEDULE))  # queued, returns at once
    await first

    assert api.sent == [(LIVING, MODE), (LIVING, SCHEDULE)]
    assert any(3.0 < delay <= 5.0 for delay in fast_sleep), fast_sleep
    assert device._pending_commands is None


async def test_failed_send_does_not_strand_the_queued_command(api, coordinator, fast_sleep):
    """A queued command must not go out AFTER a later, newer one.

    Before the fix: the mode command failed, the queued schedule setpoints
    stayed in _pending_commands, and hours later they were sent 5 s after a
    manual change, overwriting it. Sent order was MODE, MANUAL, SCHEDULE.
    """
    device = await start(coordinator)
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]

    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    await device.send_command(dict(SCHEDULE))
    with pytest.raises(KumoCloudConnectionError):
        await first

    # ...later, a manual change:
    await device.send_command(dict(MANUAL))

    assert [commands for _, commands in api.sent] == [MODE, SCHEDULE, MANUAL]
    assert api.sent[-1][1] == MANUAL
    assert device._pending_commands is None


async def test_failed_send_drops_its_optimistic_values(api, coordinator, fast_sleep):
    """After a rejected command the entity must show the cloud's values again.

    Before the fix the cached values were painted over polled data for up to
    60 s more, although the comment said the refresh reverts the UI.
    """
    device = await start(coordinator)
    api.send_results = [KumoCloudConnectionError("HTTP error: 500")]

    device.cache_commands(MANUAL)
    assert coordinator.devices[LIVING]["spCool"] == 22.0  # optimistic
    with pytest.raises(KumoCloudConnectionError):
        await device.send_command(dict(MANUAL))

    assert coordinator.cached_commands == {}
    assert coordinator.devices[LIVING]["spCool"] == 23.5  # cloud value again
    assert coordinator.devices[LIVING]["spHeat"] == 20


async def test_successful_send_keeps_its_optimistic_values(api, coordinator, fast_sleep):
    device = await start(coordinator)
    device.cache_commands(MANUAL)
    await device.send_command(dict(MANUAL))
    # Cloud still answers the old setpoints; the cache covers the gap.
    assert coordinator.devices[LIVING]["spCool"] == 22.0


async def test_cancelled_sender_drops_the_queue_loudly(api, coordinator, fast_sleep, caplog):
    """Cancelling the task that drains the queue must not strand a command.

    Before the fix the queued command stayed behind silently and went out
    after the next command: sent order was MODE, MANUAL, SCHEDULE.
    """
    device = await start(coordinator)
    api.send_gate = asyncio.Event()  # hold the first POST in flight

    first = asyncio.create_task(device.send_command(dict(MODE)))
    await settle()
    device.cache_commands(SCHEDULE)
    await device.send_command(dict(SCHEDULE))  # queued
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert device._pending_commands is None
    assert "dropping queued command" in caplog.text
    assert (LIVING, "spCool") not in coordinator.cached_commands

    api.send_gate = None
    await device.send_command(dict(MANUAL))
    assert [commands for _, commands in api.sent] == [MANUAL]


async def test_commands_arriving_while_queued_merge_last_write_wins(api, coordinator, fast_sleep):
    device = await start(coordinator)
    first = asyncio.create_task(device.send_command(dict(MODE)))
    await asyncio.sleep(0)
    await device.send_command({"spCool": 25.0, "spHeat": 20.0})
    await device.send_command({"spCool": 24.0})
    await first
    assert [commands for _, commands in api.sent] == [MODE, {"spCool": 24.0, "spHeat": 20.0}]

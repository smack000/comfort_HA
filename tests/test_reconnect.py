"""Put back what a cloud reconnect changed (reconnect.py), and availability (M).

The numbers in the test names are the plan's test list
(kumo-reconnect-mode-restore.md). The guard's clock is the test's: `clock.at(s)`
sets it to s seconds after the first poll. Cloud stamps are the real ones from
the Austin [v9] log where it has them, in their real order.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging

import pytest

from homeassistant.components.climate import HVACMode
from homeassistant.util import dt as dt_util

from custom_components.kumo_cloud import coordinator as coordinator_module
from custom_components.kumo_cloud.api import KumoCloudConnectionError
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import KumoCloudDevice
from custom_components.kumo_cloud.reconnect import (
    DECIDE_WINDOW,
    OUTAGE_CAP,
    SETTLE,
    ReconnectGuard,
    commanded_mode,
)

from .conftest import LIVING, PRIMARY, SECOND, detail, zone


class Clock:
    """The guard's clock, in seconds after the first poll."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def at(self, seconds: float) -> None:
        self.t = 1000.0 + seconds


@pytest.fixture
def clock(coordinator) -> Clock:
    c = Clock()
    coordinator._guard_clock = c
    return c


async def poll(coordinator) -> None:
    coordinator.data = await coordinator._async_update_data()


async def settle(lite_hass) -> None:
    await lite_hass.async_block_till_done(wait_background_tasks=True)


def climate_for(lite_hass, coordinator, serial: str) -> KumoCloudClimate:
    zone_id = next(
        z["id"] for z in coordinator.zones if z["adapter"]["deviceSerial"] == serial
    )
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, zone_id, serial))
    entity.hass = lite_hass
    return entity


# --- Austin 2026-12-18, Living and Kitchen (...091F), from the [v9] log ------------
# Seconds after the first poll: 11:43:41 is 0.

BEFORE = detail(
    roomTemp=22, spHeat=20, spCool=23.5, operationMode="autoHeat", humidity=47,
    connected=True, updatedAt="2026-12-18T15:50:33.000Z",  # two hours old
)
DROPPED = {**BEFORE, "connected": False}  # 11:44:41, record unchanged
DROPPED_LATER = {  # 11:45:41: the disconnect moved updatedAt
    **BEFORE, "connected": False, "updatedAt": "2026-12-18T17:44:41.744Z",
}


def pushed_placeholder(updated_at: str = "2026-12-18T17:49:42.434Z") -> dict:
    """11:49:42 and later: the push of the placeholder (nulls already dropped)."""
    return {
        "operationMode": "unset", "fanSpeed": "unset", "airDirection": "unset",
        "roomTemp": 0, "power": 1, "humidity": 47, "connected": True,
        "updatedAt": updated_at,
    }


def read_placeholder(updated_at: str = "2026-12-18T17:49:42.434Z") -> dict:
    return detail(
        roomTemp=0, spHeat=None, spCool=None, operationMode="unset", fanSpeed="unset",
        airDirection="unset", humidity=47, connected=True, updatedAt=updated_at,
    )


def back_in(mode: str = "heat", updated_at: str = "2026-12-18T17:50:27.400Z", **more):
    """11:50:27: the first real record after the reconnect."""
    return {
        "operationMode": mode, "power": 1, "spHeat": 20, "spCool": 23.5, "roomTemp": 22,
        "fanSpeed": "auto", "airDirection": "vertical", "humidity": 47,
        "connected": True, "updatedAt": updated_at, **more,
    }


async def drop_and_reconnect(coordinator, api, clock) -> None:
    """Living and Kitchen from 11:43:41 to its last placeholder push at 11:50:12."""
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: DROPPED}
    await poll(coordinator)
    for t in (120, 180, 240, 300):
        clock.at(t)
        api.details = {LIVING: DROPPED_LATER}
        await poll(coordinator)
    clock.at(361)
    coordinator.apply_push_update(LIVING, pushed_placeholder())
    clock.at(362)
    api.details = {LIVING: read_placeholder()}
    await poll(coordinator)
    clock.at(376)
    coordinator.apply_push_update(LIVING, pushed_placeholder("2026-12-18T17:49:57.400Z"))
    clock.at(391)
    coordinator.apply_push_update(LIVING, pushed_placeholder("2026-12-18T17:50:12.400Z"))


AUTO_BACK = {"operationMode": "auto", "spHeat": 20, "spCool": 23.5}


# --- 1 to 4: the reconnects that changed things ---------------------------------------


async def test_1_austin_by_push_restores_mode_and_setpoints(
    lite_hass, api, coordinator, clock, fast_sleep, caplog
):
    caplog.set_level(logging.DEBUG)
    await drop_and_reconnect(coordinator, api, clock)
    entity = climate_for(lite_hass, coordinator, LIVING)
    assert api.sent == []
    shown: list = []
    coordinator.async_add_listener(lambda: shown.append(entity.hvac_mode))

    clock.at(406)
    # The read after the send still shows heat: the unit has not taken it yet.
    api.details = {LIVING: detail(**back_in())}
    coordinator.apply_push_update(LIVING, back_in())
    # Eager: queued, and shown as pending, before the entities heard of heat.
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    await settle(lite_hass)

    assert api.sent == [(LIVING, AUTO_BACK)]
    assert shown and HVACMode.HEAT not in shown
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert (
        "Living and Kitchen (9999P0000000091F) came back from a cloud reconnect in "
        "heat (spHeat 20, spCool 23.5); before: auto (spHeat 20, spCool 23.5). "
        "Sending {'operationMode': 'auto', 'spHeat': 20, 'spCool': 23.5}"
    ) in caplog.text
    assert "watching through a cloud reconnect" in caplog.text

    # The next push in heat (the unit has not taken it yet) sends nothing more.
    clock.at(411)
    coordinator.apply_push_update(LIVING, back_in(updated_at="2026-12-18T17:50:32.356Z"))
    await settle(lite_hass)
    assert len(api.sent) == 1


async def test_2_second_floor_by_polls_restores(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Placeholder polls from 11:49:44 to 11:52:44, then heat."""
    api.zones = [zone(SECOND, "Second Floor")]
    before = {**BEFORE, "spHeat": 21, "spCool": 24.5}
    api.details = {SECOND: before}
    await poll(coordinator)
    clock.at(60)
    api.details = {SECOND: {**before, "connected": False}}
    await poll(coordinator)
    clock.at(120)
    api.details = {
        SECOND: {**before, "connected": False, "updatedAt": "2026-12-18T17:44:42.051Z"}
    }
    await poll(coordinator)
    for t, stamp in (
        (363, "2026-12-18T17:49:39.761Z"),
        (423, "2026-12-18T17:50:01.793Z"),
        (483, "2026-12-18T17:50:01.793Z"),
        (543, "2026-12-18T17:50:01.793Z"),
    ):
        clock.at(t)
        api.details = {SECOND: read_placeholder(stamp)}
        await poll(coordinator)
    assert api.sent == []
    clock.at(603)
    api.details = {SECOND: detail(
        roomTemp=22.5, spHeat=21, spCool=24.5, operationMode="heat", humidity=47,
        connected=True, updatedAt="2026-12-18T17:53:06.743Z",
    )}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [(SECOND, {"operationMode": "auto", "spHeat": 21, "spCool": 24.5})]


PRIMARY_BEFORE = detail(
    roomTemp=22, spHeat=21.5, spCool=24, operationMode="autoCool", humidity=45,
    connected=True, updatedAt="2026-12-14T18:40:00.000Z",
)
PRIMARY_BACK = detail(
    roomTemp=22, spHeat=21.5, spCool=23, operationMode="heat", humidity=45,
    connected=True, updatedAt="2026-12-14T19:21:15.900Z",
)


async def primary_drop(coordinator, api, clock) -> None:
    """Primary Bedroom 2026-12-14: 13:18:13 fine, 13:19:14 and 13:20:15 disconnected."""
    api.zones = [zone(PRIMARY, "Primary Bedroom")]
    api.details = {PRIMARY: PRIMARY_BEFORE}
    await poll(coordinator)
    clock.at(61)
    api.details = {PRIMARY: {**PRIMARY_BEFORE, "connected": False}}
    await poll(coordinator)
    clock.at(122)
    api.details = {PRIMARY: {
        **PRIMARY_BEFORE, "connected": False, "updatedAt": "2026-12-14T19:19:14.500Z",
    }}
    await poll(coordinator)


async def test_3_first_connected_record_already_real_decides(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """2026-12-14 13:21:16: back in heat, spCool 24 -> 23, no placeholder."""
    await primary_drop(coordinator, api, clock)
    clock.at(183)
    api.details = {PRIMARY: PRIMARY_BACK}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [
        (PRIMARY, {"operationMode": "auto", "spHeat": 21.5, "spCool": 24})
    ]


async def test_4_setpoints_from_home_assistant_are_the_ones_put_back(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await primary_drop(coordinator, api, clock)
    await coordinator.async_send(PRIMARY, {"spHeat": 21, "spCool": 25})
    clock.at(183)
    api.details = {PRIMARY: PRIMARY_BACK}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [
        (PRIMARY, {"spHeat": 21, "spCool": 25}),
        (PRIMARY, {"operationMode": "auto", "spHeat": 21, "spCool": 25}),
    ]


# --- 5: Home Assistant's mode during the reconnect -------------------------------------


async def test_5_mode_from_home_assistant_shown_after_the_reconnect_is_kept(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await drop_and_reconnect(coordinator, api, clock)
    await coordinator.async_send(LIVING, {"operationMode": "heat"})
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == [(LIVING, {"operationMode": "heat"})]


async def test_5_mode_from_home_assistant_lost_in_the_reconnect_is_sent_again(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """The vacation automation's command during the placeholders is the target."""
    await drop_and_reconnect(coordinator, api, clock)
    await coordinator.async_send(LIVING, {"operationMode": "cool"})
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("heat"))
    await settle(lite_hass)
    assert api.sent == [
        (LIVING, {"operationMode": "cool"}),
        (LIVING, {"operationMode": "cool", "spHeat": 20, "spCool": 23.5}),
    ]


# --- 6 to 14: what is not put back, and the timing -------------------------------------


async def test_6_reconnect_in_the_same_mode_sends_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Second Floor 2026-12-16 01:03:50 to 01:04:10, back in autoHeat."""
    api.zones = [zone(SECOND, "Second Floor")]
    before = {**BEFORE, "spHeat": 21, "spCool": 24.5, "updatedAt": "2026-12-16T05:00:00Z"}
    api.details = {SECOND: before}
    await poll(coordinator)
    clock.at(60)
    api.details = {SECOND: {
        **before, "connected": False, "updatedAt": "2026-12-16T07:03:50.488Z",
    }}
    await poll(coordinator)
    clock.at(120)
    api.details = {SECOND: {**before, "updatedAt": "2026-12-16T07:04:10.054Z"}}
    await poll(coordinator)
    # A change at the wall after the settle time: kept.
    clock.at(120 + SETTLE + 10)
    api.details = {SECOND: {
        **before, "operationMode": "heat", "updatedAt": "2026-12-16T07:07:00.000Z",
    }}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == []


async def test_7_change_without_a_reconnect_sign_is_kept(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """A wall remote change, and the 2026-12-14 03:13 shape (decision 6)."""
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(30)
    coordinator.apply_push_update(LIVING, back_in())
    clock.at(60)
    api.details = {LIVING: detail(
        roomTemp=18, spHeat=20, spCool=24, operationMode="cool", connected=True,
        updatedAt="2026-12-18T17:51:00.000Z",
    )}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == []


async def outage(coordinator, api, clock, minutes: float) -> None:
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: DROPPED}
    await poll(coordinator)
    clock.at(minutes * 60)
    coordinator.apply_push_update(LIVING, pushed_placeholder())


async def test_8_outage_over_20_min_is_not_put_back(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await outage(coordinator, api, clock, 21)
    # More placeholders of the same outage do not start a second watch.
    clock.at(21 * 60 + 15)
    coordinator.apply_push_update(LIVING, pushed_placeholder("2026-12-18T17:49:57.400Z"))
    clock.at(21 * 60 + 30)
    coordinator.apply_push_update(LIVING, pushed_placeholder("2026-12-18T17:50:12.400Z"))
    clock.at(21 * 60 + 45)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == []


async def test_8_outage_under_20_min_is_put_back(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await outage(coordinator, api, clock, 19)
    clock.at(19 * 60 + 45)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]


async def test_8_placeholder_long_after_the_last_report_is_not_put_back(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """No drop seen (Home Assistant could not poll): the outage counts as long."""
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(OUTAGE_CAP + 60)
    coordinator.apply_push_update(LIVING, pushed_placeholder())
    clock.at(OUTAGE_CAP + 100)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == []


@pytest.mark.parametrize(("minutes", "restored"), [(9, True), (11, False)])
async def test_9_decision_window(
    lite_hass, api, coordinator, clock, fast_sleep, minutes, restored
):
    await drop_and_reconnect(coordinator, api, clock)
    clock.at(361 + minutes * 60)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == ([(LIVING, AUTO_BACK)] if restored else [])


@pytest.mark.parametrize(
    ("later", "placeholder_between", "restored"),
    [(60, False, True), (SETTLE + 10, False, False), (SETTLE + 10, True, True)],
)
async def test_10_settle_time(
    lite_hass, api, coordinator, clock, fast_sleep, later, placeholder_between, restored
):
    await drop_and_reconnect(coordinator, api, clock)
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("autoHeat"))  # as before
    if placeholder_between:
        clock.at(430)
        coordinator.apply_push_update(
            LIVING, pushed_placeholder("2026-12-18T17:51:00.000Z")
        )
    clock.at(406 + later)
    coordinator.apply_push_update(LIVING, back_in(updated_at="2026-12-18T17:55:00.000Z"))
    await settle(lite_hass)
    assert api.sent == ([(LIVING, AUTO_BACK)] if restored else [])


async def test_11_records_older_than_one_taken_decide_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await drop_and_reconnect(coordinator, api, clock)
    # The cloud's record from before the reconnect, read after the placeholder.
    clock.at(400)
    api.details = {LIVING: {**BEFORE, "operationMode": "heat"}}
    await poll(coordinator)
    # A push as before, then a read that started before it, in heat.
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("autoHeat"))
    clock.at(407)
    api.details = {LIVING: detail(**back_in(updated_at="2026-12-18T17:50:20.000Z"))}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == []


async def test_12_drop_reconnect_drop_reconnect_is_one_watch(
    lite_hass, api, coordinator, clock, fast_sleep
):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: DROPPED}
    await poll(coordinator)
    clock.at(120)
    coordinator.apply_push_update(LIVING, pushed_placeholder())
    clock.at(180)
    api.details = {LIVING: {**DROPPED, "updatedAt": "2026-12-18T17:51:00.000Z"}}
    await poll(coordinator)
    # A mode push without `connected` while dropped again decides nothing.
    clock.at(300)
    heat = back_in(updated_at="2026-12-18T17:51:30.000Z")
    del heat["connected"]
    coordinator.apply_push_update(LIVING, heat)
    await settle(lite_hass)
    assert api.sent == []
    # Back after the first reconnect's 10 minutes, inside the second's.
    clock.at(120 + DECIDE_WINDOW + 60)
    coordinator.apply_push_update(LIVING, back_in(updated_at="2026-12-18T17:52:00.000Z"))
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]


async def test_13_placeholder_first_after_start_sends_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    api.details = {LIVING: read_placeholder()}
    await poll(coordinator)
    clock.at(45)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == []


async def test_14_failed_restore_is_logged_not_raised(
    lite_hass, api, coordinator, clock, fast_sleep, caplog
):
    await drop_and_reconnect(coordinator, api, clock)
    api.send_results = [KumoCloudConnectionError("cloud down")]
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert (
        "Could not set Living and Kitchen (9999P0000000091F) back after the reconnect"
        in caplog.text
    )


# --- 15: placeholder null setpoints (J) ---------------------------------------------------


async def test_15_placeholder_read_keeps_the_setpoints(lite_hass, api, coordinator):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator, LIVING)
    assert (entity.target_temperature_low, entity.target_temperature_high) == (68, 74)
    api.details = {LIVING: read_placeholder()}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spHeat"] == 20
    assert coordinator.devices[LIVING]["spCool"] == 23.5
    assert (entity.target_temperature_low, entity.target_temperature_high) == (68, 74)


async def test_15_placeholder_read_does_not_confirm_a_setpoint_command(
    lite_hass, api, coordinator, fast_sleep
):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    # The read after the send is a placeholder: its null spHeat shows nothing.
    api.details = {LIVING: read_placeholder()}
    await coordinator.async_send(LIVING, {"spHeat": 20})
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spHeat": 20}]
    api.details = {LIVING: detail(**back_in("autoHeat"))}
    await poll(coordinator)
    assert not coordinator.pending.get(LIVING)


async def test_15_null_setpoint_in_a_real_record_is_kept_as_is(api, coordinator):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    api.details = {LIVING: {**BEFORE, "spAuto": None, "updatedAt": "2026-12-18T16:00:00Z"}}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spAuto"] is None


# --- 16, 17 -----------------------------------------------------------------------------


async def test_16_unit_off_before_comes_back_running(
    lite_hass, api, coordinator, clock, fast_sleep
):
    off = {**BEFORE, "operationMode": "off", "power": 0}
    api.details = {LIVING: off}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: {**off, "connected": False}}
    await poll(coordinator)
    clock.at(120)
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == [(LIVING, {"operationMode": "off"})]


async def test_17_setpoints_moved_in_the_same_mode_are_put_back(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await primary_drop(coordinator, api, clock)
    clock.at(183)
    api.details = {PRIMARY: {**PRIMARY_BACK, "operationMode": "autoCool"}}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [(PRIMARY, {"spHeat": 21.5, "spCool": 24})]


async def test_17_setpoints_from_home_assistant_are_the_target(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await primary_drop(coordinator, api, clock)
    await coordinator.async_send(PRIMARY, {"spHeat": 21, "spCool": 25})
    clock.at(183)
    api.details = {PRIMARY: {**PRIMARY_BACK, "operationMode": "autoCool"}}
    await poll(coordinator)
    await settle(lite_hass)
    # HA's command, then HA's setpoints again (not the 21.5 / 24 from before).
    assert api.sent == [
        (PRIMARY, {"spHeat": 21, "spCool": 25}),
        (PRIMARY, {"spHeat": 21, "spCool": 25}),
    ]


# --- 18, 19, 20: commands and partial reports ----------------------------------------------


async def test_18_after_a_restore_lagging_reports_start_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    await drop_and_reconnect(coordinator, api, clock)
    clock.at(406)
    # The read after the send lags: still heat.
    api.details = {LIVING: detail(**back_in(updated_at="2026-12-18T17:50:32.356Z"))}
    coordinator.apply_push_update(LIVING, back_in())
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]
    # The lagging heat read did not become the mode to put back.
    assert coordinator._guards[LIVING].known["mode"] == "auto"
    # A REST poll still serving the placeholder: older, ignored.
    clock.at(422)
    api.details = {LIVING: read_placeholder()}
    await poll(coordinator)
    assert coordinator._guards[LIVING].watch is None
    clock.at(482)
    api.details = {LIVING: detail(**back_in(
        "autoHeat", updated_at="2026-12-18T17:51:40.000Z"
    ))}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]
    assert not coordinator.pending.get(LIVING)


async def test_19_mode_set_just_before_a_drop_is_not_reverted(
    lite_hass, api, coordinator, clock, fast_sleep
):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    # Home Assistant sets cool; the reads still show auto (the cloud lags).
    await coordinator.async_send(LIVING, {"operationMode": "cool"})
    clock.at(30)
    api.details = {LIVING: DROPPED}
    await poll(coordinator)
    clock.at(90)
    api.details = {LIVING: detail(**back_in("cool"))}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == [(LIVING, {"operationMode": "cool"})]


async def test_20_partial_pushes_neither_reconnect_nor_decide(
    lite_hass, api, coordinator, clock, fast_sleep
):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: DROPPED_LATER}
    await poll(coordinator)
    clock.at(90)
    # Setpoints alone, no `connected`: not a reconnect, not the target.
    coordinator.apply_push_update(
        LIVING, {"spHeat": 18, "updatedAt": "2026-12-18T17:45:00.000Z"}
    )
    assert coordinator._guards[LIVING].watch.reconnected is None
    clock.at(120)
    # A mode without power: the reconnect, but no mode to decide with.
    coordinator.apply_push_update(LIVING, {
        "operationMode": "heat", "connected": True,
        "updatedAt": "2026-12-18T17:46:00.000Z",
    })
    await settle(lite_hass)
    assert api.sent == []
    clock.at(130)
    coordinator.apply_push_update(LIVING, back_in(updated_at="2026-12-18T17:46:10.000Z"))
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]


async def test_6_primary_bedroom_one_poll_drop_sends_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Primary Bedroom 2026-12-15 20:55: one disconnected poll, back unchanged."""
    api.zones = [zone(PRIMARY, "Primary Bedroom")]
    api.details = {PRIMARY: {**PRIMARY_BEFORE, "updatedAt": "2026-12-16T01:00:00Z"}}
    await poll(coordinator)
    clock.at(60)
    api.details = {PRIMARY: {
        **PRIMARY_BEFORE, "connected": False, "updatedAt": "2026-12-16T02:54:47.000Z",
    }}
    await poll(coordinator)
    clock.at(85)
    api.details = {PRIMARY: {**PRIMARY_BEFORE, "updatedAt": "2026-12-16T02:56:12.355Z"}}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == []


async def test_command_while_settling_is_sent_once(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Round 1: HA's command after the unit came back as before, then a lagging read."""
    await drop_and_reconnect(coordinator, api, clock)
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("autoHeat"))  # as before: settling
    clock.at(420)
    # The read after the send lags: still auto, same stamp.
    api.details = {LIVING: detail(**back_in("autoHeat"))}
    await coordinator.async_send(LIVING, {"operationMode": "heat"})
    await settle(lite_hass)
    assert api.sent == [(LIVING, {"operationMode": "heat"})]


async def test_wall_change_while_flagged_disconnected_is_kept(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """The cloud flags a working unit; it is set to heat at the wall meanwhile."""
    now = dt_util.utcnow()

    def ago(seconds: float) -> str:
        return (now - timedelta(seconds=seconds)).isoformat()

    change = ago(900)
    api.details = {LIVING: detail(
        operationMode="autoHeat", updatedAt=ago(1000), lastStatusChangeAt=ago(2000),
    )}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: detail(
        operationMode="autoHeat", connected=False, updatedAt=ago(890),
        lastStatusChangeAt=change,
    )}
    await poll(coordinator)
    clock.at(300)
    # Still flagged, still reporting: the wall remote set heat.
    api.details = {LIVING: detail(
        operationMode="heat", connected=False, updatedAt=ago(200),
        lastStatusChangeAt=change,
    )}
    await poll(coordinator)
    clock.at(600)
    api.details = {LIVING: detail(
        operationMode="heat", connected=True, updatedAt=ago(10),
        lastStatusChangeAt=ago(11),
    )}
    await poll(coordinator)
    await settle(lite_hass)
    assert api.sent == []


async def test_send_before_the_first_read_is_remembered(api, coordinator, fast_sleep):
    await coordinator.async_send(LIVING, {"operationMode": "cool"})
    assert coordinator._guards[LIVING].known == {"mode": "cool"}


async def test_11_read_in_flight_across_a_push_decides_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """A read started before a newer push, finishing after it (round 1)."""
    await drop_and_reconnect(coordinator, api, clock)
    gate = asyncio.Event()
    api.details = {LIVING: detail(**back_in(updated_at="2026-12-18T17:50:20.000Z"))}
    api.detail_gates = [gate]
    clock.at(400)
    slow = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await asyncio.sleep(0)
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("autoHeat"))
    gate.set()
    await slow
    await settle(lite_hass)
    assert api.sent == []


async def test_first_drop_record_is_not_a_report(api, coordinator, clock):
    """Round 2: the drop record itself, recent and without lastStatusChangeAt."""
    recent = (dt_util.utcnow() - timedelta(seconds=30)).isoformat()
    api.details = {LIVING: detail(updatedAt=recent)}
    await poll(coordinator)
    clock.at(60)
    api.details = {LIVING: detail(connected=False, updatedAt=recent)}
    await poll(coordinator)
    watch = coordinator._guards[LIVING].watch
    assert watch is not None and watch.outage_from == 1000.0  # the last real report


async def test_read_in_flight_does_not_undo_a_pushed_drop(api, coordinator, clock):
    """Round 2: the read's connected=True lost to the newer status push."""
    stamp = (dt_util.utcnow() - timedelta(seconds=30)).isoformat()
    api.details = {LIVING: detail(updatedAt=stamp)}
    await poll(coordinator)
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await asyncio.sleep(0)
    clock.at(30)
    coordinator.apply_push_update(LIVING, {"connected": False})
    gate.set()
    await slow
    watch = coordinator._guards[LIVING].watch
    assert watch is not None and watch.reconnected is None


async def test_one_poll_with_a_new_adapter_flag_is_not_a_second_drop(api, coordinator):
    """Round 2: disconnected and reporting; then the flag moves to the adapter."""
    now = dt_util.utcnow()

    def ago(seconds: float) -> str:
        return (now - timedelta(seconds=seconds)).isoformat()

    api.details = {LIVING: detail(
        connected=False, updatedAt=ago(60), lastStatusChangeAt=ago(600),
    )}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    assert device.available is True
    record = detail(updatedAt=ago(20), lastStatusChangeAt=ago(600))
    del record["connected"]
    api.zones = [disconnected_zone()]
    api.details = {LIVING: record}
    await poll(coordinator)
    assert device.available is True


async def test_unknown_flag_keeps_the_old_rule(api, coordinator):
    now = dt_util.utcnow()
    api.details = {LIVING: detail(
        connected=None, updatedAt=(now - timedelta(seconds=30)).isoformat(),
        lastStatusChangeAt=(now - timedelta(seconds=30, milliseconds=5)).isoformat(),
    )}
    await poll(coordinator)
    assert KumoCloudDevice(coordinator, "zone-091F", LIVING).available is True


async def test_push_that_lost_every_field_is_not_shown_to_the_guard(api, coordinator):
    """Round 1: a stale push must not move the guard's ordering."""
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    guard = coordinator._guards[LIVING]
    newest = guard.newest
    assert not coordinator.apply_push_update(
        LIVING, {**back_in(), "updatedAt": "2026-12-18T15:00:00.000Z"}
    )
    assert guard.newest == newest and guard.known["mode"] == "auto"


@pytest.mark.parametrize("with_status_stamp", [True, False])
async def test_austin_replay_on_the_real_clock_sends_once(
    lite_hass, api, coordinator, clock, fast_sleep, monkeypatch, with_status_stamp
):
    """Round 2 (Fable F7): 12-18 with recent stamps, so the availability test
    (and decision 10) sees them as production would, with and without the
    disconnect moving lastStatusChangeAt. The same single restore either way."""
    start = dt_util.utcnow()

    def at(seconds: float) -> datetime:
        return start + timedelta(seconds=seconds)

    disconnect = at(60) - timedelta(milliseconds=200)
    before = detail(
        roomTemp=22, spHeat=20, spCool=23.5, operationMode="autoHeat",
        connected=True, updatedAt=iso(at(-7200)), lastStatusChangeAt=iso(at(-86400)),
    )

    async def poll_at(seconds: float, record: dict) -> None:
        frozen(monkeypatch, at(seconds))
        clock.at(seconds)
        api.details = {LIVING: record}
        await poll(coordinator)

    await poll_at(0, before)
    await poll_at(60, {**before, "connected": False})
    later = {**before, "connected": False, "updatedAt": iso(disconnect)}
    if with_status_stamp:
        later["lastStatusChangeAt"] = iso(disconnect - timedelta(milliseconds=14))
    for seconds in (120, 180, 240, 300):
        await poll_at(seconds, later)
    frozen(monkeypatch, at(361))
    clock.at(361)
    coordinator.apply_push_update(LIVING, pushed_placeholder(iso(at(361))))
    await poll_at(362, {**read_placeholder(iso(at(361))), "lastStatusChangeAt": iso(at(361))})
    frozen(monkeypatch, at(406))
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in(updated_at=iso(at(406))))
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]


async def wait_for_read(api, before: int) -> None:
    while api.detail_requests == before:
        await asyncio.sleep(0)


async def test_status_drop_during_a_poll_is_tracked_at_once(api, coordinator):
    """Round 3: the device's own flag needs no new zone list."""
    stamp = (dt_util.utcnow() - timedelta(seconds=10)).isoformat()
    api.details = {LIVING: detail(updatedAt=stamp)}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow = asyncio.ensure_future(poll(coordinator))
    await wait_for_read(api, api.detail_requests)
    coordinator.apply_push_update(LIVING, {"connected": False})
    assert device.available is False
    gate.set()
    await slow
    assert coordinator._zones_stale == 0


async def test_cancelled_poll_leaves_no_stale_zones(api, coordinator):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    api.detail_gates = [asyncio.Event()]
    slow = asyncio.ensure_future(poll(coordinator))
    await wait_for_read(api, api.detail_requests)
    assert coordinator._zones_stale == 1
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow
    assert coordinator._zones_stale == 0


async def test_unstamped_drop_with_fields_is_not_a_report(api, coordinator, clock):
    """Round 3: a drop without its own updatedAt cannot borrow the held one."""
    stamp = (dt_util.utcnow() - timedelta(seconds=10)).isoformat()
    api.details = {LIVING: detail(updatedAt=stamp)}
    await poll(coordinator)
    clock.at(30)
    coordinator.apply_push_update(
        LIVING, {"connected": False, "operationMode": "heat", "power": 1}
    )
    watch = coordinator._guards[LIVING].watch
    assert watch is not None and watch.target["mode"] == "auto"


async def test_read_losing_an_equal_stamp_mode_decides_nothing(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Round 3: the read's heat lost to a push of the same stamp in auto."""
    await drop_and_reconnect(coordinator, api, clock)
    same = "2026-12-18T17:50:40.000Z"
    api.details = {LIVING: detail(**back_in(updated_at=same))}
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await wait_for_read(api, api.detail_requests)
    clock.at(406)
    coordinator.apply_push_update(LIVING, back_in("autoHeat", updated_at=same))
    gate.set()
    await slow
    await settle(lite_hass)
    assert api.sent == []


async def test_read_out_across_a_pushed_reconnect_is_not_judged(
    lite_hass, api, coordinator, clock, fast_sleep
):
    """Round 3 (Fable): a read from before a status-push reconnect must not
    settle the watch; the real report after it still decides."""
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    clock.at(30)
    coordinator.apply_push_update(LIVING, {"connected": False})
    api.details = {LIVING: DROPPED_LATER}
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow = asyncio.ensure_future(coordinator.async_refresh_device(LIVING))
    await wait_for_read(api, api.detail_requests)
    clock.at(40)
    coordinator.apply_push_update(LIVING, {"connected": True})
    gate.set()
    await slow
    assert coordinator._guards[LIVING].watch.settle_until is None
    clock.at(190)
    coordinator.apply_push_update(LIVING, back_in(updated_at="2026-12-18T17:50:32.356Z"))
    await settle(lite_hass)
    assert api.sent == [(LIVING, AUTO_BACK)]


async def test_removed_unit_forgets_its_guard(api, coordinator):
    api.details = {LIVING: BEFORE}
    await poll(coordinator)
    assert LIVING in coordinator._guards
    api.zones = []
    await poll(coordinator)
    assert LIVING not in coordinator._guards


# --- 21 to 24: availability (M) -------------------------------------------------------------
# 23 (no lastStatusChangeAt, first record: today's rule) is the existing tests in
# tests/test_coordinator.py, unchanged.


def iso(moment: datetime) -> str:
    return moment.isoformat()


def disconnected_zone() -> dict:
    z = zone(LIVING, "Living and Kitchen")
    z["adapter"]["connected"] = False
    return z


def frozen(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: moment)


async def test_21_record_written_by_the_disconnect_is_not_a_report(
    api, coordinator, monkeypatch
):
    scheduled = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later",
        lambda hass, delay, action: scheduled.append((delay, action)) or (lambda: None),
    )
    now = dt_util.utcnow()
    changed = now - timedelta(seconds=30)
    api.zones = [disconnected_zone()]
    api.details = {LIVING: detail(
        connected=False, updatedAt=iso(changed + timedelta(milliseconds=11)),
        lastStatusChangeAt=iso(changed),
    )}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    assert device.available is False  # was True: 30 s old
    assert scheduled == []

    api.details = {LIVING: detail(
        connected=False, updatedAt=iso(now - timedelta(seconds=20)),
        lastStatusChangeAt=iso(now - timedelta(seconds=90)),
    )}
    await poll(coordinator)
    assert device.available is True  # the adapter reported 70 s after the change
    delay, action = scheduled[-1]
    assert 279 <= delay <= 282  # 300 - 20, plus one second
    notified = []
    coordinator.async_add_listener(lambda: notified.append(device.available))
    frozen(monkeypatch, now + timedelta(seconds=delay))
    action(None)
    assert notified == [False]


async def test_22_status_push_disconnect_is_unavailable_at_once(api, coordinator):
    now = dt_util.utcnow()
    api.zones = [disconnected_zone()]
    api.details = {LIVING: detail(
        connected=True, updatedAt=iso(now - timedelta(seconds=10)),
        lastStatusChangeAt=iso(now - timedelta(days=1)),
    )}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    assert device.available is True
    coordinator.apply_push_update(LIVING, {"connected": False})
    assert device.available is False  # was True: a 10 s old record
    coordinator.apply_push_update(
        LIVING, {"roomTemp": 22, "updatedAt": iso(now - timedelta(seconds=2))}
    )
    assert device.available is True  # it reported after the drop


async def test_adapter_only_drop_is_unavailable_at_once(api, coordinator):
    """A record without `connected` follows the adapter's flag (round 1)."""
    now = dt_util.utcnow()
    record = detail(updatedAt=iso(now - timedelta(seconds=10)))
    del record["connected"]
    api.details = {LIVING: record}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    assert device.available is True
    api.zones = [disconnected_zone()]
    await poll(coordinator)
    assert device.available is False  # was True: a 10 s old record


async def test_first_record_after_a_failed_fetch_keeps_todays_rule(api, coordinator):
    now = dt_util.utcnow()
    api.zones = [disconnected_zone()]
    api.details = {LIVING: KumoCloudConnectionError("down")}
    await poll(coordinator)
    api.details = {LIVING: detail(connected=False, updatedAt=iso(now - timedelta(seconds=60)))}
    await poll(coordinator)
    assert KumoCloudDevice(coordinator, "zone-091F", LIVING).available is True


async def test_24_austin_replay_availability(
    lite_hass, api, coordinator, clock, fast_sleep, monkeypatch
):
    """12-18 by polls: unavailable from 11:44:41 to 11:48:43, then back, never off."""
    start = dt_util.utcnow()

    def at(seconds: float) -> datetime:
        return start + timedelta(seconds=seconds)

    disconnect = at(60) - timedelta(milliseconds=200)
    before = detail(
        roomTemp=22, spHeat=20, spCool=23.5, operationMode="autoHeat",
        connected=True, updatedAt=iso(at(-7200)), lastStatusChangeAt=iso(at(-86400)),
    )
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    seen = []

    async def poll_at(seconds: float, record: dict) -> None:
        frozen(monkeypatch, at(seconds))
        clock.at(seconds)
        api.details = {LIVING: record}
        await poll(coordinator)
        entity = climate_for(lite_hass, coordinator, LIVING)
        seen.append((seconds, device.available, entity.hvac_mode))

    await poll_at(0, before)
    await poll_at(60, {**before, "connected": False})
    later = {
        **before, "connected": False, "updatedAt": iso(disconnect),
        "lastStatusChangeAt": iso(disconnect - timedelta(milliseconds=14)),
    }
    for seconds in (120, 180, 240, 300):
        await poll_at(seconds, later)
    reconnect = at(361)
    await poll_at(362, {
        **read_placeholder(iso(reconnect)),
        "lastStatusChangeAt": iso(reconnect - timedelta(milliseconds=11)),
    })
    assert [(t, up) for t, up, _ in seen] == [
        (0, True), (60, False), (120, False), (180, False), (240, False),
        (300, False), (362, True),
    ]
    assert all(mode != HVACMode.OFF for _, _, mode in seen)


# --- 25: the guard on its own ------------------------------------------------------------------

T0 = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
AUTO = {
    "operationMode": "autoHeat", "power": 1, "spHeat": 20, "spCool": 23.5,
    "connected": True,
}
HEAT = {**AUTO, "operationMode": "heat"}
PLACEHOLDER_SIGN = {"connected": True}


def s(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def reconnecting() -> ReconnectGuard:
    guard = ReconnectGuard()
    guard.observe(AUTO, placeholder=False, updated_at=s(0), now=0)
    guard.observe({"connected": False}, placeholder=False, updated_at=s(60), now=60)
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(120), now=120)
    return guard


def decide(guard: ReconnectGuard, record: dict, at: float, **kw):
    return guard.observe(record, placeholder=False, updated_at=s(at), now=at, **kw).restore


def test_25_first_newer_report_decides_once():
    guard = reconnecting()
    restore = decide(guard, HEAT, 150)
    assert restore.payload == {"operationMode": "auto", "spHeat": 20, "spCool": 23.5}
    assert decide(guard, HEAT, 160) is None


def test_25_report_not_newer_than_the_signs_does_not_decide():
    guard = reconnecting()
    assert decide(guard, HEAT, 120) is None  # the placeholder's own stamp
    assert decide(guard, HEAT, 121) is not None


def test_25_window_over_ends_the_watch_at_the_next_record():
    guard = reconnecting()
    late = 120 + DECIDE_WINDOW + 5
    assert decide(guard, HEAT, late) is None
    assert guard.watch is None and guard.known["mode"] == "heat"


def test_25_late_sign_ends_the_watch_and_starts_none():
    """A drop after the window must not revive the watch (round 1)."""
    guard = reconnecting()
    late = 120 + DECIDE_WINDOW + 1
    guard.observe({"connected": False}, placeholder=False, updated_at=s(late), now=late)
    assert guard.watch is None
    assert decide(guard, HEAT, late + 40) is None


def test_25_equal_stamp_placeholder_does_not_cancel_the_settle():
    guard = reconnecting()
    decide(guard, AUTO, 150)  # as before: settling
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(150), now=160)
    assert guard.watch.settle_until is not None
    assert decide(guard, HEAT, 150 + SETTLE + 1) is None


def test_25_new_drop_after_a_settled_watch_is_watched():
    guard = reconnecting()
    decide(guard, AUTO, 150)
    late = 150 + SETTLE + 60
    guard.observe({"connected": False}, placeholder=False, updated_at=s(late), now=late)
    assert guard.watch is not None


def test_25_rolled_back_sign_keeps_the_pre_watch_bar():
    """A record rolled back past the 300 s reset does not lower the bar."""
    guard = ReconnectGuard()
    guard.observe(AUTO, placeholder=False, updated_at=s(100), now=0)
    guard.observe({"connected": False}, placeholder=False, updated_at=s(90), now=400)
    assert decide(guard, {**HEAT, "connected": True}, 95) is None
    assert decide(guard, HEAT, 101) is not None


def test_25_command_while_settling_ends_the_watch():
    guard = reconnecting()
    decide(guard, AUTO, 150)
    guard.commanded({"operationMode": "heat"})
    assert guard.watch is None
    # The lagging read in the old mode is no reconnect undoing anything.
    assert decide(guard, AUTO, 151) is None


def test_25_drop_at_the_settle_deadline_is_watched():
    """Round 2: settle capped at the window's end, then a new drop."""
    guard = reconnecting()
    decide(guard, AUTO, 120 + DECIDE_WINDOW - 10)
    assert guard.watch.settle_until == 120 + DECIDE_WINDOW
    late = 120 + DECIDE_WINDOW + 1
    guard.observe({"connected": False}, placeholder=False, updated_at=s(late), now=late)
    assert guard.watch is not None


def test_25_setpoint_only_report_after_the_reconnect_is_remembered():
    guard = ReconnectGuard()
    guard.observe(
        {"operationMode": "autoHeat", "power": 1, "spHeat": 20, "connected": True},
        placeholder=False, updated_at=s(0), now=0,
    )
    guard.observe({"connected": False}, placeholder=False, updated_at=s(60), now=60)
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(120), now=120)
    guard.observe({"spCool": 25, "connected": True}, placeholder=False, updated_at=s(130), now=130)
    assert guard.known["spCool"] == 25
    assert "spCool" not in guard.watch.target


def test_25_flagged_record_after_the_reconnect_does_not_set_the_target():
    """Round 2 (Fable F1): decision 10 applies before the reconnect only."""
    guard = reconnecting()
    flagged = {**HEAT, "connected": False}
    guard.observe(flagged, placeholder=False, updated_at=s(150), now=150, reporting=True)
    assert guard.watch.target["mode"] == "auto"
    assert decide(guard, HEAT, 200).payload["operationMode"] == "auto"


def test_25_fan_command_while_settling_keeps_the_watch():
    """Round 2 (Fable F2): only a mode or setpoint command ends it."""
    guard = reconnecting()
    decide(guard, AUTO, 150)
    assert guard.commanded({"fanSpeed": "low"}) is None
    assert guard.watch is not None
    assert decide(guard, HEAT, 170) is not None


def test_25_flagged_unit_that_reports_is_followed():
    guard = ReconnectGuard()
    guard.observe(AUTO, placeholder=False, updated_at=s(0), now=0)
    flagged = {**HEAT, "connected": False}
    guard.observe(flagged, placeholder=False, updated_at=s(300), now=300, reporting=True)
    assert guard.watch.target["mode"] == "heat"
    assert decide(guard, HEAT, 600) is None


def test_25_only_a_real_report_rearms_the_guard():
    guard = ReconnectGuard()
    guard.observe(AUTO, placeholder=False, updated_at=s(0), now=0)
    late = OUTAGE_CAP + 60
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(late), now=late)
    assert guard.watch is None  # ended at once: the outage was too long
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(late + 10), now=late + 10)
    guard.observe({"connected": True}, placeholder=False, updated_at=s(late + 15), now=late + 15)
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(late + 20), now=late + 20)
    assert guard.watch is None  # a status alone does not rearm it
    decide(guard, AUTO, late + 25)
    guard.observe(PLACEHOLDER_SIGN, placeholder=True, updated_at=s(late + 30), now=late + 30)
    assert guard.watch is not None


def test_25_locked_values_are_not_overwritten():
    guard = ReconnectGuard()
    guard.observe(AUTO, placeholder=False, updated_at=s(0), now=0)
    guard.commanded({"operationMode": "cool", "spCool": 25})
    guard.observe(AUTO, placeholder=False, updated_at=s(1), now=1, locked={"mode", "spCool"})
    assert guard.known == {"mode": "cool", "spHeat": 20, "spCool": 25}


def test_25_commanded_during_a_watch_sets_the_target():
    guard = reconnecting()
    guard.commanded({"operationMode": "cool", "spHeat": 19, "spCool": 25})
    assert decide(guard, HEAT, 150).payload == {
        "operationMode": "cool", "spHeat": 19, "spCool": 25,
    }


def test_25_partial_target_sends_only_known_setpoints():
    guard = ReconnectGuard()
    guard.observe(
        {"operationMode": "autoHeat", "power": 1, "spHeat": 20, "connected": True},
        placeholder=False, updated_at=s(0), now=0,
    )
    guard.observe({"connected": False}, placeholder=False, updated_at=s(60), now=60)
    assert decide(guard, HEAT, 120).payload == {"operationMode": "auto", "spHeat": 20}


def test_25_small_setpoint_difference_is_not_a_change():
    guard = reconnecting()
    assert decide(guard, {**AUTO, "spCool": 23.7}, 150) is None
    assert guard.watch is not None  # settling


def test_25_commanded_mode():
    assert commanded_mode({"operationMode": "autoCool", "power": 1}) == "auto"
    assert commanded_mode({"operationMode": "auto", "power": 1}) == "auto"
    assert commanded_mode({"operationMode": "heat", "power": 0}) == "off"
    assert commanded_mode({"power": 0}) == "off"
    assert commanded_mode({"operationMode": "vent", "power": 1}) == "vent"
    assert commanded_mode({"operationMode": "somethingNew", "power": 1}) is None
    assert commanded_mode({"operationMode": "heat"}) is None  # no power
    assert commanded_mode({"power": 1}) is None


def test_refused_mode_with_nothing_known_ends_the_watch():
    """A refusal leaves no mode to put back: the watch ends instead of failing
    on the next report."""
    from custom_components.kumo_cloud.reconnect import ReconnectGuard, _Watch

    guard = ReconnectGuard(known={"mode": "heat", "spHeat": 20.0})
    guard.watch = _Watch(target={"mode": "cool", "spHeat": 20.0}, outage_from=0.0, bar=None)
    guard.armed = False
    guard.refused({"operationMode"}, {"spHeat": 20.0})  # no power: no mode known
    assert guard.watch is None
    assert guard.armed
    assert "mode" not in guard.known


def test_refused_setpoint_goes_back_in_the_watch_target():
    from custom_components.kumo_cloud.reconnect import ReconnectGuard, _Watch

    guard = ReconnectGuard(known={"mode": "heat", "spHeat": 24.0})
    guard.watch = _Watch(target={"mode": "heat", "spHeat": 24.0}, outage_from=0.0, bar=None)
    guard.refused({"spHeat"}, {"power": 1, "operationMode": "heat", "spHeat": 19.0})
    assert guard.known["spHeat"] == 19.0
    assert guard.watch.target == {"mode": "heat", "spHeat": 19.0}

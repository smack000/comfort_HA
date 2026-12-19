"""Coordinator: placeholder records, retained data, re-authentication."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.kumo_cloud.api import KumoCloudAuthError, KumoCloudConnectionError
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import KumoCloudDevice

from .conftest import LIVING, SECOND, detail, zone


def climate_for(lite_hass, coordinator, serial: str = LIVING) -> KumoCloudClimate:
    zone_id = next(
        z["id"] for z in coordinator.zones if z["adapter"]["deviceSerial"] == serial
    )
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, zone_id, serial))
    entity.hass = lite_hass
    return entity


async def poll(coordinator) -> None:
    coordinator.data = await coordinator._async_update_data()


# --- placeholder record -----------------------------------------------------

# Austin's log, verbatim values:
#   18:03:08 Device details fetched for ...073F: roomTemp=0, spHeat=22, spCool=25,
#            operationMode=unset, power=1, fanSpeed=unset, airDirection=unset, humidity=43
#   18:04:09 Device details fetched for ...073F: roomTemp=22.5, spHeat=22, spCool=25,
#            operationMode=heat, power=1, fanSpeed=auto, airDirection=vertical, humidity=43
# and Home Assistant's history for climate.second_floor:
#   18:02:08 heat_cool   18:03:08 off   18:04:09 heat
BEFORE = detail(roomTemp=22.5, spHeat=22, spCool=25, operationMode="autoHeat", humidity=43)
PLACEHOLDER = detail(
    roomTemp=0, spHeat=22, spCool=25, operationMode="unset",
    fanSpeed="unset", airDirection="unset", humidity=43,
)
AFTER = detail(roomTemp=22.5, spHeat=22, spCool=25, operationMode="heat", humidity=43)


async def test_placeholder_record_does_not_report_off(
    lite_hass, api, coordinator, caplog, fast_sleep
):
    api.zones = [zone(SECOND, "Second Floor")]
    # Real reads carry updatedAt; the reconnect guard orders records by it.
    api.details = {SECOND: {**BEFORE, "updatedAt": "2026-11-29T00:00:00Z"}}
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator, SECOND)
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert entity.state_attributes["current_temperature"] == 72  # 22.5 C

    api.details = {SECOND: {**PLACEHOLDER, "updatedAt": "2026-11-29T00:03:07Z"}}
    await poll(coordinator)
    # Before the fix: HVACMode.OFF and 32 (0 C), fan mode "unset".
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert entity.state == "heat_cool"
    assert entity.state_attributes["current_temperature"] == 72
    assert entity.fan_mode == "auto"
    assert entity.swing_mode == "lowest"
    assert "placeholder" in caplog.text

    # The reconnect left the unit in heat: the mode from before is sent back
    # with its setpoints (reconnect.py), and shows at once.
    api.details = {SECOND: {**AFTER, "updatedAt": "2026-11-29T00:04:08Z"}}
    await poll(coordinator)
    await lite_hass.async_block_till_done(wait_background_tasks=True)
    assert api.sent == [(SECOND, {"operationMode": "auto", "spHeat": 22, "spCool": 25})]
    assert entity.hvac_mode == HVACMode.HEAT_COOL


async def test_placeholder_on_first_poll_is_unknown_not_off(lite_hass, api, coordinator):
    api.details = {LIVING: PLACEHOLDER}
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator)
    assert entity.hvac_mode is None
    assert entity.state is None  # Home Assistant writes this as "unknown"
    assert entity.hvac_action is None
    assert entity.state_attributes["current_temperature"] is None
    assert entity.fan_mode is None


async def test_placeholder_through_single_device_refresh(lite_hass, api, coordinator):
    await poll(coordinator)
    api.details = {LIVING: PLACEHOLDER}
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.devices[LIVING]["operationMode"] == "autoHeat"
    assert coordinator.devices[LIVING]["roomTemp"] == 21.5


async def test_unknown_mode_string_is_unknown_not_off(lite_hass, api, coordinator):
    api.details = {LIVING: detail(operationMode="somethingNew")}
    await poll(coordinator)
    assert climate_for(lite_hass, coordinator).hvac_mode is None


async def test_power_zero_is_off(lite_hass, api, coordinator):
    api.details = {LIVING: detail(power=0, operationMode="off")}
    await poll(coordinator)
    assert climate_for(lite_hass, coordinator).hvac_mode == HVACMode.OFF


# --- retained side data -----------------------------------------------------


async def test_failed_profile_fetch_keeps_previous_profile(lite_hass, api, coordinator):
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator)
    modes, features = entity.hvac_modes, entity.supported_features
    assert HVACMode.HEAT_COOL in modes
    assert (entity.min_temp, entity.max_temp) == (50, 88)

    api.profile = KumoCloudConnectionError("HTTP error: 502")
    api.status = KumoCloudConnectionError("HTTP error: 502")
    await poll(coordinator)

    # Before the fix: hvac_modes lost heat_cool (so a set_hvac_mode heat_cool
    # in that minute was refused by Home Assistant) and min/max fell back to
    # 16-30 C.
    assert entity.hvac_modes == modes
    assert entity.supported_features == features
    assert (entity.min_temp, entity.max_temp) == (50, 88)
    assert coordinator.device_statuses[LIVING]["firmwareVersion"] == "02.08.08"


@pytest.mark.parametrize("answer", [None, []])
async def test_empty_profile_answer_replaces_the_previous_profile(api, coordinator, answer):
    """Only a failed fetch keeps last poll's profile; an answer of nothing is taken as is."""
    await poll(coordinator)
    assert coordinator.device_profiles[LIVING]

    api.profile = answer
    await poll(coordinator)

    assert coordinator.device_profiles[LIVING] == []


async def test_profile_failing_on_first_poll_recovers_without_restart(lite_hass, api, coordinator):
    from homeassistant.components.climate import ClimateEntityFeature

    api.profile = KumoCloudConnectionError("HTTP error: 502")
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator)
    assert not entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE

    from .conftest import PROFILE

    api.profile = PROFILE
    await poll(coordinator)
    # Before the fix the features were fixed in __init__ for the entity's life.
    assert entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    assert entity.supported_features & ClimateEntityFeature.FAN_MODE


async def test_failed_detail_fetch_keeps_previous_detail(lite_hass, api, coordinator):
    await poll(coordinator)
    api.details = {LIVING: KumoCloudConnectionError("HTTP error: 500")}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spCool"] == 23.5


# --- authentication ---------------------------------------------------------


def with_entry(coordinator) -> None:
    coordinator.config_entry = SimpleNamespace(
        data={"username": "user@example.com", "password": "pw"}
    )


async def test_401_refreshes_and_retries_once(api, coordinator):
    api.zones_errors = [KumoCloudAuthError("Authentication failed")]
    data = await coordinator._async_update_data()
    assert api.calls == ["get_zones", "refresh", "get_zones"]
    assert LIVING in data["devices"]


async def test_401_that_persists_fails_instead_of_looping(api, coordinator):
    """Before the fix this recursed without limit (refresh ok, 401, refresh ok...)."""
    api.zones_errors = [KumoCloudAuthError("Authentication failed")] * 50
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert api.calls == ["get_zones", "refresh", "get_zones"]


async def test_rejected_refresh_token_falls_back_to_login(api, coordinator):
    """Before the fix a rejected refresh token failed every poll until restart."""
    with_entry(coordinator)
    api.zones_errors = [KumoCloudAuthError("Authentication failed")]
    api.refresh_error = KumoCloudAuthError("Refresh token expired")
    data = await coordinator._async_update_data()
    assert api.calls == ["get_zones", "refresh", "login:user@example.com", "get_zones"]
    assert LIVING in data["devices"]


async def test_rejected_credentials_start_reauth(api, coordinator):
    with_entry(coordinator)
    api.zones_errors = [KumoCloudAuthError("Authentication failed")]
    api.refresh_error = KumoCloudAuthError("Refresh token expired")
    api.login_error = KumoCloudAuthError("Invalid username or password")
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_cloud_down_during_reauth_is_a_plain_update_failure(api, coordinator):
    with_entry(coordinator)
    api.zones_errors = [KumoCloudAuthError("Authentication failed")]
    api.refresh_error = KumoCloudConnectionError("Connection error during refresh")
    with pytest.raises(UpdateFailed, match="Error communicating with API"):
        await coordinator._async_update_data()


async def test_connection_error_is_an_update_failure(api, coordinator):
    api.zones_errors = [KumoCloudConnectionError("Connection error: DNS")]
    with pytest.raises(UpdateFailed, match="Error communicating with API"):
        await coordinator._async_update_data()


# --- availability on recent telemetry (connected: false) ----------------------

import asyncio  # noqa: E402
from datetime import timedelta  # noqa: E402

from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.kumo_cloud import coordinator as coordinator_module  # noqa: E402
from custom_components.kumo_cloud.coordinator import FieldStamp  # noqa: E402


def ago(seconds: float) -> str:
    return (dt_util.utcnow() - timedelta(seconds=seconds)).isoformat()


def disconnected_zone() -> dict:
    z = zone(LIVING, "Living and Kitchen")
    z["adapter"]["connected"] = False
    return z


async def device_with(api, coordinator, **overrides) -> KumoCloudDevice:
    api.zones = [disconnected_zone()]
    api.details = {LIVING: detail(**overrides)}
    await poll(coordinator)
    return KumoCloudDevice(coordinator, "zone-091F", LIVING)


async def test_recent_telemetry_keeps_unit_available(api, coordinator):
    device = await device_with(api, coordinator, connected=False, updatedAt=ago(60))
    assert device.available is True


async def test_frozen_record_goes_unavailable_after_300s(api, coordinator):
    device = await device_with(api, coordinator, connected=False, updatedAt=ago(301))
    assert device.available is False


async def test_missing_updated_at_is_unavailable(api, coordinator):
    device = await device_with(api, coordinator, connected=False)
    assert device.available is False


async def test_future_updated_at_is_unavailable(api, coordinator):
    device = await device_with(api, coordinator, connected=False, updatedAt=ago(-30))
    assert device.available is False


@pytest.mark.parametrize("value", ["2026-12-15T10:00:00", "garbage", 12345])
async def test_naive_or_garbage_updated_at_is_unavailable(api, coordinator, value):
    device = await device_with(api, coordinator, connected=False, updatedAt=value)
    assert device.available is False


async def test_connected_true_is_available_whatever_the_age(api, coordinator):
    device = await device_with(api, coordinator, connected=True, updatedAt=ago(86400))
    assert device.available is True


async def test_unavailability_published_without_a_poll(api, coordinator, monkeypatch):
    """The 300 s limit holds while polls fail: a timer tells the entities."""
    scheduled = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later",
        lambda hass, delay, action: scheduled.append((delay, action)) or (lambda: None),
    )
    device = await device_with(api, coordinator, connected=False, updatedAt=ago(60))
    assert device.available is True
    delay, action = scheduled[-1]
    assert 239 <= delay <= 242  # 300 - 60, plus one second
    notified = []
    coordinator.async_add_listener(lambda: notified.append(device.available))
    later = dt_util.utcnow() + timedelta(seconds=delay)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: later)
    action(later)
    assert notified == [False]


async def test_no_expiry_timer_for_connected_unit(api, coordinator, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later",
        lambda hass, delay, action: scheduled.append(delay) or (lambda: None),
    )
    await device_with(api, coordinator, connected=True, updatedAt=ago(60))
    assert scheduled == []


# --- an older read never overwrites a newer value -------------------------------


def at(seconds: float) -> str:
    """An updatedAt `seconds` from a fixed base time."""
    return (BASE + timedelta(seconds=seconds)).isoformat()


BASE = dt_util.utcnow().replace(microsecond=0) - timedelta(minutes=10)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_slow_poll_does_not_overwrite_newer_refresh(api, coordinator):
    api.details = {LIVING: detail(spCool=23.0, updatedAt=at(0))}
    await poll(coordinator)

    api.details = {LIVING: detail(spCool=23.5, updatedAt=at(30))}
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow_poll = asyncio.ensure_future(coordinator._async_update_data())
    await settle()  # the poll's GET has read updatedAt T+30 s and is held

    api.details = {LIVING: detail(spCool=24, updatedAt=at(60))}
    await coordinator.async_refresh_device(LIVING)
    assert coordinator.devices[LIVING]["spCool"] == 24

    gate.set()
    await slow_poll
    assert coordinator.devices[LIVING]["spCool"] == 24
    assert coordinator.devices[LIVING]["updatedAt"] == at(60)


async def test_same_updated_at_later_observation_wins(api, coordinator):
    api.details = {LIVING: detail(spCool=23.0, updatedAt=at(0))}
    await poll(coordinator)
    api.details = {LIVING: detail(spCool=24.0, updatedAt=at(0))}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spCool"] == 24.0


async def test_newer_updated_at_wins_whatever_the_order(api, coordinator):
    api.details = {LIVING: detail(spCool=23.0, updatedAt=at(0))}
    await poll(coordinator)

    # The poll starts first but its record is the later one.
    api.details = {LIVING: detail(spCool=25.0, updatedAt=at(90))}
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow_poll = asyncio.ensure_future(coordinator._async_update_data())
    await settle()

    api.details = {LIVING: detail(spCool=24.0, updatedAt=at(60))}
    await coordinator.async_refresh_device(LIVING)
    gate.set()
    await slow_poll
    assert coordinator.devices[LIVING]["spCool"] == 25.0


def test_field_stamp_bound_after_300s():
    held = FieldStamp(BASE + timedelta(seconds=120), BASE)
    older_record = BASE + timedelta(seconds=60)
    assert not FieldStamp(older_record, BASE + timedelta(seconds=299)).supersedes(held)
    assert FieldStamp(older_record, BASE + timedelta(seconds=301)).supersedes(held)


async def test_read_with_older_updated_at_wins_after_300s(api, coordinator, monkeypatch):
    """A record the cloud rolled back (stale adapter) is shown again after 300 s."""
    api.details = {LIVING: detail(spCool=26.5, updatedAt=at(0))}
    await poll(coordinator)
    pushed_at = dt_util.utcnow()
    assert coordinator.apply_push_update(
        LIVING, {"spCool": 24.0, "updatedAt": at(120)}, pushed_at
    )

    real = dt_util.utcnow
    for offset, expected in ((299, 24.0), (301, 26.5)):
        monkeypatch.setattr(
            coordinator_module.dt_util, "utcnow",
            lambda o=offset: pushed_at + timedelta(seconds=o),
        )
        await poll(coordinator)
        assert coordinator.devices[LIVING]["spCool"] == expected, offset
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", real)


async def test_placeholder_read_keeps_held_stamps(api, coordinator, caplog):
    """A placeholder field is not an observation: an in-flight older push still wins."""
    api.details = {LIVING: detail(operationMode="heat", updatedAt=at(0))}
    await poll(coordinator)
    api.details = {LIVING: detail(operationMode="unset", fanSpeed="unset",
                                  airDirection="unset", roomTemp=0, updatedAt=at(60))}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["operationMode"] == "heat"
    assert coordinator.apply_push_update(
        LIVING, {"operationMode": "cool", "updatedAt": at(30)}, BASE + timedelta(seconds=30)
    )
    assert coordinator.devices[LIVING]["operationMode"] == "cool"


async def test_late_refresh_of_removed_device_is_dropped(api, coordinator):
    """A single-unit read that finishes after the unit left the zone list."""
    api.zones = [zone(LIVING, "Living and Kitchen"), zone(SECOND, "Second Floor")]
    api.details = {LIVING: detail(), SECOND: detail()}
    await poll(coordinator)

    gate = asyncio.Event()
    api.detail_gates = [gate]
    late = asyncio.ensure_future(coordinator.async_refresh_device(SECOND))
    await settle()
    api.zones = [zone(LIVING, "Living and Kitchen")]
    await poll(coordinator)
    assert SECOND not in coordinator.devices
    gate.set()
    await late
    assert SECOND not in coordinator.devices
    assert SECOND not in coordinator._field_stamps



async def test_expiry_follows_adapter_flag_from_the_same_poll(api, coordinator, monkeypatch):
    """A record without connected takes the adapter's flag from the new zone list."""
    live = set()

    def call_later(hass, delay, action):
        timer = object()
        live.add(timer)
        return lambda: live.discard(timer)

    monkeypatch.setattr(coordinator_module, "async_call_later", call_later)
    record = detail(updatedAt=ago(60))
    del record["connected"]
    api.zones = [zone(LIVING, "Living and Kitchen")]  # adapter connected
    api.details = {LIVING: record}
    await poll(coordinator)
    assert not live
    api.zones = [disconnected_zone()]
    await poll(coordinator)
    # 1.5.0: the record is from before the drop, so the unit is unavailable at
    # once (no timer); a record written after the drop gets one.
    assert not live
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    assert device.available is False
    newer = detail(updatedAt=ago(10))
    del newer["connected"]
    api.details = {LIVING: newer}
    await poll(coordinator)
    assert device.available is True
    assert len(live) == 1, "no expiry timer for a disconnected unit reporting"



async def test_small_clock_skew_keeps_unit_available(api, coordinator):
    """updatedAt is the cloud's clock; a few seconds ahead still counts as recent."""
    device = await device_with(api, coordinator, connected=False, updatedAt=ago(-3))
    assert device.available is True



async def test_expiry_timers_cancelled_and_not_rearmed_after_shutdown(
    api, coordinator, monkeypatch
):
    live = set()

    def call_later(hass, delay, action):
        timer = object()
        live.add(timer)
        return lambda: live.discard(timer)

    monkeypatch.setattr(coordinator_module, "async_call_later", call_later)
    record = detail(updatedAt=ago(60))
    del record["connected"]
    api.zones = [disconnected_zone()]
    api.details = {LIVING: record}
    await poll(coordinator)
    assert len(live) == 1
    await coordinator.async_shutdown()
    assert not live
    coordinator._schedule_availability_expiry(LIVING)
    assert not live



async def test_expiry_passed_before_its_timer_is_published_at_once(
    api, coordinator, monkeypatch
):
    """A poll that finds the window already over publishes it, not at its end."""
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda hass, delay, action: (lambda: None)
    )
    record = detail(updatedAt=ago(60))
    del record["connected"]
    api.zones = [disconnected_zone()]
    api.details = {LIVING: record}
    await poll(coordinator)
    assert LIVING in coordinator._expiry_timers
    notified = []
    coordinator.async_add_listener(lambda: notified.append(True))
    coordinator.devices[LIVING] = {**record, "updatedAt": ago(400)}
    coordinator._schedule_availability_expiry(LIVING)
    assert notified == [True]



async def test_stale_read_is_not_remembered_for_placeholder_fills(api, coordinator):
    """A read that lost a field to a newer one does not become the value a
    later placeholder read is judged on."""
    await poll(coordinator)
    coordinator._last_read[LIVING] = {"fanSpeed": "auto"}
    shown = {**coordinator.devices[LIVING], "fanSpeed": "quiet"}
    kept = {**shown, "fanSpeed": "auto"}  # a newer held value won
    coordinator._remember_read(LIVING, shown, kept)
    assert coordinator._last_read[LIVING]["fanSpeed"] == "auto"


async def test_failed_read_is_kept_at_once_like_a_good_one(
    api, coordinator, fast_sleep, monkeypatch
):
    """A unit whose read fails keeps its record at that moment, not at the poll's end.

    Its telemetry window had ended before the timer fired: the entities are
    told while the poll is still reading the next unit, and see the unit
    unavailable with the record it had. A pending command the held record
    happens to show is not cleared: nothing was read.
    """
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda hass, delay, action: (lambda: None)
    )
    record = detail(updatedAt=ago(60))
    del record["connected"]
    api.zones = [disconnected_zone(), zone(SECOND, "Second Floor")]
    api.details = {LIVING: record, SECOND: detail()}
    await poll(coordinator)
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    async with asyncio.timeout(5):
        await device.send_command({"spCool": 24})  # the readback still says 23.5
    assert coordinator.apply_push_update(LIVING, {"spCool": 24}) is True
    assert coordinator.devices[LIVING]["spCool"] == 24  # the held record shows it
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 24}]
    assert LIVING in coordinator._expiry_timers and device.available is True
    held = {**coordinator.devices[LIVING], "updatedAt": ago(400)}
    stored = coordinator.devices[LIVING] = dict(held)
    api.details[LIVING] = KumoCloudConnectionError("HTTP error: 500")
    seen = []
    remove = coordinator.async_add_listener(
        lambda: seen.append((device.available, dict(coordinator.devices[LIVING])))
    )
    first, second = asyncio.Event(), asyncio.Event()
    first.set()
    api.detail_gates = [first, second]
    task = asyncio.create_task(coordinator._async_update_data())
    async with asyncio.timeout(5):
        while not seen and not task.done():
            await asyncio.sleep(0)
    assert not task.done()  # the second unit's read is still out
    assert seen == [(False, held)]
    second.set()
    async with asyncio.timeout(5):
        await task
    remove()
    assert coordinator.devices[LIVING] == held
    assert coordinator.devices[LIVING] is not stored  # the fallback is a stored copy
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 24}]
    assert device.device_data["spCool"] == 24


async def test_failed_first_read_leaves_an_empty_record(api, coordinator):
    """No earlier data to fall back to: the unit is known, with nothing to show."""
    api.details[LIVING] = KumoCloudConnectionError("HTTP error: 500")
    await poll(coordinator)
    assert coordinator.devices == {LIVING: {}}
    assert KumoCloudDevice(coordinator, "zone-091F", LIVING).device_data == {}

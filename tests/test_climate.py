"""Climate entity against the real Home Assistant ClimateEntity base class."""

from __future__ import annotations

import importlib
import logging

import pytest

from homeassistant.components.climate import ClimateEntity, HVACAction, HVACMode
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.kumo_cloud import climate as climate_module
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.temperature import c_to_f as _c_to_f, f_to_c as _f_to_c
from custom_components.kumo_cloud.coordinator import KumoCloudDevice

from .conftest import LIVING, detail


async def make(lite_hass, api, coordinator, **overrides) -> KumoCloudClimate:
    api.details = {LIVING: detail(**overrides)}
    coordinator.data = await coordinator._async_update_data()
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, "zone-091F", LIVING))
    entity.hass = lite_hass
    entity.async_write_ha_state = lambda: None
    return entity


def test_no_deprecated_temperature_members(caplog):
    """Austin's log, 2026-12-03 07:05:18, five warnings of this form:

    KumoCloudClimate provides the deprecated temperature_unit, this will stop
    working in Home Assistant 2027.11, use native_temperature_unit instead

    Home Assistant logs them when the class is created, so re-create it.
    """
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        pytest.skip("Home Assistant older than 2026.11")
    with caplog.at_level(logging.WARNING):
        importlib.reload(climate_module)
    assert "deprecated" not in caplog.text
    for name in (
        "native_temperature_unit",
        "native_current_temperature",
        "native_target_temperature",
        "native_target_temperature_high",
        "native_target_temperature_low",
    ):
        assert name in vars(climate_module.KumoCloudClimate)


async def test_state_attributes_fahrenheit(lite_hass, api, coordinator):
    """Values from Austin's log: spHeat=20 spCool=23.5 is the 68/74 schedule."""
    entity = await make(lite_hass, api, coordinator, roomTemp=21.5, spHeat=20, spCool=23.5)
    attrs = entity.state_attributes
    assert entity.state == "heat_cool"
    assert attrs["target_temp_low"] == 68
    assert attrs["target_temp_high"] == 74
    assert attrs["temperature"] is None
    assert attrs["current_temperature"] == 70  # Mitsubishi table: 21.5 C shows as 70 F
    caps = entity.capability_attributes
    assert (caps["min_temp"], caps["max_temp"], caps["target_temp_step"]) == (50, 88, 1.0)
    assert HVACMode.HEAT_COOL in caps["hvac_modes"]


async def test_state_attributes_celsius(lite_hass, api, coordinator):
    lite_hass.config.units = METRIC_SYSTEM
    entity = await make(lite_hass, api, coordinator, roomTemp=21.5, spHeat=20, spCool=23.5)
    attrs = entity.state_attributes
    assert (attrs["target_temp_low"], attrs["target_temp_high"]) == (20, 23.5)
    assert attrs["current_temperature"] == 21.5
    assert entity.target_temperature_step == 0.5


# Every (requested F -> sent C) pair in Austin's log, 2026-11-26 to 12-08.
LOGGED_F_TO_C = {
    60: 15.5, 65: 18.0, 66: 18.5, 67: 19.5, 68: 20.0, 69: 21.0, 70: 21.5,
    71: 22.0, 72: 22.5, 73: 23.0, 74: 23.5, 75: 24.0, 76: 24.5, 77: 25.0,
    78: 25.5, 80: 26.5,
}


@pytest.mark.parametrize(("fahrenheit", "celsius"), sorted(LOGGED_F_TO_C.items()))
def test_fahrenheit_to_celsius_matches_the_log(fahrenheit, celsius):
    assert _f_to_c(fahrenheit) == celsius


@pytest.mark.parametrize("fahrenheit", range(50, 89))
def test_setpoint_round_trip(fahrenheit):
    """What the user sets is what the entity shows back, over the whole range."""
    assert _c_to_f(_f_to_c(fahrenheit)) == fahrenheit


async def test_set_temperature_range_in_heat_cool(lite_hass, api, coordinator, fast_sleep):
    """Replays 2026-12-06 23:00: target 78/71 -> {'spCool': 25.5, 'spHeat': 22.0}."""
    entity = await make(lite_hass, api, coordinator)
    await entity.async_set_temperature(target_temp_high=78.0, target_temp_low=71.0)
    assert api.sent == [(LIVING, {"spCool": 25.5, "spHeat": 22.0})]


async def test_set_hvac_mode_heat_cool_sends_auto(lite_hass, api, coordinator, fast_sleep):
    """Replays 2026-11-28 19:00: {'operationMode': 'auto', 'spCool': 24.5, 'spHeat': 21.5}."""
    entity = await make(lite_hass, api, coordinator, operationMode="heat", spHeat=21.5, spCool=24.5)
    await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    assert api.sent == [(LIVING, {"operationMode": "auto", "spCool": 24.5, "spHeat": 21.5})]


async def test_set_temperature_with_hvac_mode_is_one_command(lite_hass, api, coordinator, fast_sleep):
    """The vacation guard's call: cool -> heat_cool 60/80 in one batch."""
    entity = await make(lite_hass, api, coordinator, operationMode="cool")
    await entity.async_set_temperature(
        hvac_mode=HVACMode.HEAT_COOL, target_temp_low=60.0, target_temp_high=80.0
    )
    assert api.sent == [(LIVING, {"operationMode": "auto", "spCool": 26.5, "spHeat": 15.5})]


@pytest.mark.parametrize("reported", ["autoHeat", "autoCool", "auto"])
async def test_turn_on_commands_auto_not_the_reported_substate(
    lite_hass, api, coordinator, fast_sleep, reported
):
    """Before the fix turn_on sent operationMode 'autoHeat' / 'autoCool' back.

    Those are what the cloud reports while a unit in auto is heating or
    cooling (51,737 of 51,961 polls in Austin's log); the command is 'auto'.
    """
    entity = await make(lite_hass, api, coordinator, operationMode=reported)
    await entity.async_turn_on()
    assert api.sent[0][1]["operationMode"] == "auto"


async def test_turn_on_keeps_a_plain_mode(lite_hass, api, coordinator, fast_sleep):
    entity = await make(lite_hass, api, coordinator, operationMode="heat")
    await entity.async_turn_on()
    assert api.sent[0][1]["operationMode"] == "heat"


async def test_hvac_action_auto_heat(lite_hass, api, coordinator):
    entity = await make(lite_hass, api, coordinator, roomTemp=18.0, spHeat=20, spCool=23.5)
    assert entity.hvac_action == HVACAction.HEATING
    entity = await make(lite_hass, api, coordinator, roomTemp=21.5, spHeat=20, spCool=23.5)
    assert entity.hvac_action == HVACAction.IDLE


async def test_unavailable_when_cloud_says_disconnected(lite_hass, api, coordinator):
    entity = await make(lite_hass, api, coordinator, connected=False)
    assert entity.available is False
    entity = await make(lite_hass, api, coordinator, connected=True)
    assert entity.available is True


def test_every_module_imports():
    """All platform modules import on the installed Home Assistant."""
    for name in (
        "", ".api", ".config_flow", ".const", ".coordinator", ".climate", ".sensor",
        ".push", ".last_hvac_mode",
    ):
        importlib.import_module(f"custom_components.kumo_cloud{name}")


# --- turn_on restores the last mode set through Home Assistant ------------------

NO_HEAT_PROFILE = [
    {
        "numberOfFanSpeeds": 5,
        "hasModeHeat": False,
        "hasModeCool": True,
        "hasModeAuto": True,
        "minimumSetPoints": {"cool": 16, "auto": 16},
        "maximumSetPoints": {"cool": 31, "auto": 31},
    }
]


async def report(api, coordinator, **overrides) -> None:
    """The cloud reports a new record for the unit, read by a poll."""
    api.details = {LIVING: detail(**overrides)}
    coordinator.data = await coordinator._async_update_data()


async def test_turn_on_restores_mode_set_by_set_hvac_mode(lite_hass, api, coordinator, fast_sleep):
    entity = await make(lite_hass, api, coordinator, operationMode="cool")
    await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    await entity.async_turn_off()
    await report(api, coordinator, operationMode="off", power=0)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "auto"


@pytest.mark.parametrize("mode", [{"hvac_mode": HVACMode.HEAT_COOL}, {}])
async def test_turn_on_after_an_undone_off_restores_heat_cool(
    lite_hass, api, coordinator, fast_sleep, mode
):
    """Austin 2026-12-21: off was undone by a late heat_cool command, the unit ran
    as "cool", and turn_on kept that."""
    entity = await make(lite_hass, api, coordinator, operationMode="autoCool")
    await entity.async_set_temperature(target_temp_low=64, target_temp_high=75, **mode)
    await entity.async_turn_off()
    coordinator.pending[LIVING].clear()
    await report(api, coordinator, operationMode="cool", spHeat=17.5, spCool=24)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "auto"


async def test_turn_on_restores_mode_from_set_temperature_kwarg(
    lite_hass, api, coordinator, fast_sleep
):
    entity = await make(lite_hass, api, coordinator, operationMode="cool")
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=68)
    await entity.async_turn_off()
    await report(api, coordinator, operationMode="off", power=0)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "heat"


async def test_set_temperature_with_current_mode_is_remembered(
    lite_hass, api, coordinator, fast_sleep
):
    """hvac_mode equal to the current mode sends no mode, but is still the user's choice."""
    entity = await make(lite_hass, api, coordinator, operationMode="heat")
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=68)
    assert "operationMode" not in api.sent[-1][1]
    await report(api, coordinator, operationMode="off", power=0)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "heat"


async def test_refused_set_temperature_is_not_remembered(lite_hass, api, coordinator, fast_sleep):
    from homeassistant.exceptions import ServiceValidationError

    entity = await make(lite_hass, api, coordinator, operationMode="off", power=0)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=200)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "cool"


async def test_reported_mode_is_not_remembered(lite_hass, api, coordinator, fast_sleep):
    """Austin's reconnect glitch: the cloud reports cool though HA set heat_cool."""
    entity = await make(lite_hass, api, coordinator, operationMode="heat")
    await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    await report(api, coordinator, operationMode="cool")
    await entity.async_turn_off()
    await report(api, coordinator, operationMode="off", power=0)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "auto"


async def test_remembered_mode_missing_from_profile_falls_back(
    lite_hass, api, coordinator, fast_sleep
):
    entity = await make(lite_hass, api, coordinator, operationMode="cool")
    await entity.async_set_hvac_mode(HVACMode.HEAT)
    await report(api, coordinator, operationMode="heat")  # the cloud shows it
    api.profile = NO_HEAT_PROFILE
    await report(api, coordinator, operationMode="off", power=0)
    assert HVACMode.HEAT not in entity.hvac_modes
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "cool"


async def test_turn_on_without_memory_keeps_v133_fallback(lite_hass, api, coordinator, fast_sleep):
    entity = await make(lite_hass, api, coordinator, operationMode="off", power=0)
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "cool"


async def test_turn_on_running_unit_ignores_memory(lite_hass, api, coordinator, fast_sleep):
    """A mode set outside HA (Comfort app, wall controller) is not overridden."""
    entity = await make(lite_hass, api, coordinator, operationMode="cool")
    await entity.async_set_hvac_mode(HVACMode.HEAT)
    await report(api, coordinator, operationMode="heat")  # the cloud shows it
    await report(api, coordinator, operationMode="cool")  # then set at the wall
    await entity.async_turn_on()
    assert api.sent[-1][1]["operationMode"] == "cool"


# --- humidity as the standard current_humidity -----------------------------------


async def test_current_humidity_from_device_record(lite_hass, api, coordinator):
    entity = await make(lite_hass, api, coordinator, humidity=45)
    assert entity.current_humidity == 45
    assert entity.state_attributes["current_humidity"] == 45


async def test_current_humidity_falls_back_to_adapter(lite_hass, api, coordinator):
    api.zones[0]["adapter"]["humidity"] = 47
    record = detail()
    del record["humidity"]
    api.details = {LIVING: record}
    coordinator.data = await coordinator._async_update_data()
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, "zone-091F", LIVING))
    entity.hass = lite_hass
    assert entity.current_humidity == 47


async def test_current_humidity_none_without_reading(lite_hass, api, coordinator):
    record = detail()
    del record["humidity"]
    api.details = {LIVING: record}
    coordinator.data = await coordinator._async_update_data()
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, "zone-091F", LIVING))
    entity.hass = lite_hass
    assert entity.current_humidity is None
    assert "current_humidity" not in entity.state_attributes


async def test_no_custom_humidity_attribute(lite_hass, api, coordinator):
    entity = await make(lite_hass, api, coordinator, humidity=45)
    assert "humidity" not in (entity.extra_state_attributes or {})
    assert "humidity" not in entity.state_attributes


async def test_device_info_without_model_or_a_first_read(lite_hass, api, coordinator):
    """A missing or null model, or no record yet, gives no model, not an error."""
    coordinator.data = await coordinator._async_update_data()
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, "zone-091F", LIVING))
    coordinator.devices[LIVING]["model"] = None
    info = entity.device_info
    assert info["name"] == "Living and Kitchen"
    assert "model" not in info and "sw_version" not in info
    coordinator.devices[LIVING] = {}
    info = entity.device_info
    assert "model" not in info and "serial_number" not in info
    coordinator.devices[LIVING] = {
        "model": {"materialDescription": "PVA-A18", "serialProfile": "prof"},
        "serialNumber": "SN1",
    }
    info = entity.device_info
    assert (info["model"], info["sw_version"], info["serial_number"]) == (
        "PVA-A18",
        "prof",
        "SN1",
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_temp_high": 66.0},  # 18.5 C, below the heat shown (20 C)
        {"target_temp_low": 76.0},  # 24.5 C, above the cool shown (23.5 C)
        {"target_temp_low": 74.0},  # 23.5 C, the same as the cool shown
        {"target_temp_low": 75.0, "target_temp_high": 72.0},
    ],
)
async def test_a_range_that_would_be_inverted_is_refused(
    lite_hass, api, coordinator, fast_sleep, kwargs
):
    """One side alone is checked against the other side shown: the unit would get a
    heat setpoint at or above its cool one."""
    from homeassistant.exceptions import ServiceValidationError

    entity = await make(lite_hass, api, coordinator)
    with pytest.raises(ServiceValidationError, match="below"):
        await entity.async_set_temperature(**kwargs)
    assert api.sent == []


async def test_a_switch_to_heat_cool_keeps_an_inverted_pair_as_before(
    lite_hass, api, coordinator, fast_sleep
):
    """No setpoint asked for: the mode goes out with what the unit has, as it always
    did, also when that pair is inverted (spHeat 22 over spCool 21 in cool)."""
    entity = await make(lite_hass, api, coordinator, operationMode="cool", spHeat=22, spCool=21)
    await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT_COOL)
    assert [commands for _, commands in api.sent] == [
        {"operationMode": "auto", "spHeat": 22, "spCool": 21}
    ] * 2


async def test_one_side_that_keeps_a_range_goes_out(lite_hass, api, coordinator, fast_sleep):
    entity = await make(lite_hass, api, coordinator)
    await entity.async_set_temperature(target_temp_high=78.0)
    assert api.sent == [(LIVING, {"spCool": 25.5, "spHeat": 20})]

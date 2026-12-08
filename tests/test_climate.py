"""Climate entity against the real Home Assistant ClimateEntity base class."""

from __future__ import annotations

import importlib
import logging

import pytest

from homeassistant.components.climate import ClimateEntity, HVACAction, HVACMode
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.kumo_cloud import climate as climate_module
from custom_components.kumo_cloud.climate import KumoCloudClimate, _c_to_f, _f_to_c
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
    for name in ("", ".api", ".config_flow", ".const", ".coordinator", ".climate", ".sensor"):
        importlib.import_module(f"custom_components.kumo_cloud{name}")

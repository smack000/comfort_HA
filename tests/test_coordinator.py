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


async def test_placeholder_record_does_not_report_off(lite_hass, api, coordinator, caplog):
    api.zones = [zone(SECOND, "Second Floor")]
    api.details = {SECOND: BEFORE}
    await poll(coordinator)
    entity = climate_for(lite_hass, coordinator, SECOND)
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert entity.state_attributes["current_temperature"] == 72  # 22.5 C

    api.details = {SECOND: PLACEHOLDER}
    await poll(coordinator)
    # Before the fix: HVACMode.OFF and 32 (0 C), fan mode "unset".
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert entity.state == "heat_cool"
    assert entity.state_attributes["current_temperature"] == 72
    assert entity.fan_mode == "auto"
    assert entity.swing_mode == "lowest"
    assert "placeholder" in caplog.text

    api.details = {SECOND: AFTER}
    await poll(coordinator)
    assert entity.hvac_mode == HVACMode.HEAT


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

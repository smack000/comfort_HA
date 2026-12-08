"""The whole integration inside a running Home Assistant, with a fake cloud.

Needs pytest-homeassistant-custom-component (skipped without it): the config
entry is set up for real, entities are registered, and states and service
calls go through Home Assistant's own state machine and service registry.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM  # noqa: E402

from custom_components.kumo_cloud.api import KumoCloudAuthError  # noqa: E402
from custom_components.kumo_cloud.const import DOMAIN  # noqa: E402

from .conftest import LIVING, PRIMARY, SECOND, detail, zone  # noqa: E402

ENTITIES = {
    "climate.living_and_kitchen": LIVING,
    "climate.second_floor": SECOND,
    "climate.primary_bedroom": PRIMARY,
}


@pytest.fixture
def austin(api):
    """Austin's three zones with values taken from its log."""
    api.zones = [
        zone(LIVING, "Living and Kitchen"),
        zone(SECOND, "Second Floor"),
        zone(PRIMARY, "Primary Bedroom"),
    ]
    api.details = {
        LIVING: detail(roomTemp=21.5, spHeat=20, spCool=23.5, operationMode="autoHeat"),
        SECOND: detail(roomTemp=22.5, spHeat=21, spCool=24.5, operationMode="autoCool"),
        PRIMARY: detail(
            roomTemp=21, spHeat=21.5, spCool=24, operationMode="autoHeat",
            fanSpeed="superPowerful",
        ),
    }
    return api


async def setup(hass, api) -> MockConfigEntry:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kumo Cloud - Example House",
        data={
            "username": "user@example.com",
            "password": "pw",
            "site_id": "site-1",
            "access_token": "stored-access",
            "refresh_token": "stored-refresh",
        },
    )
    entry.add_to_hass(hass)
    with patch("custom_components.kumo_cloud.KumoCloudAPI", return_value=api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_setup_states_service_call_and_placeholder(
    hass, enable_custom_integrations, austin, caplog
):
    with caplog.at_level(logging.WARNING):
        entry = await setup(hass, austin)
    assert entry.state is ConfigEntryState.LOADED
    assert "deprecated" not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    # All three units: heat_cool, live temperature, Fahrenheit setpoints.
    for entity_id in ENTITIES:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state == "heat_cool", entity_id
    living = hass.states.get("climate.living_and_kitchen")
    assert living.attributes["current_temperature"] == 70
    assert living.attributes["target_temp_low"] == 68
    assert living.attributes["target_temp_high"] == 74
    assert living.attributes["temperature"] is None
    assert "heat_cool" in living.attributes["hvac_modes"]
    assert (living.attributes["min_temp"], living.attributes["max_temp"]) == (50, 88)
    assert hass.states.get("climate.primary_bedroom").attributes["fan_mode"] == "powerful"

    # The schedule's call, through Home Assistant's own service validation.
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": "climate.living_and_kitchen",
            "target_temp_low": 71,
            "target_temp_high": 78,
        },
        blocking=True,
    )
    assert austin.sent == [(LIVING, {"spCool": 25.5, "spHeat": 22.0})]
    living = hass.states.get("climate.living_and_kitchen")
    assert (living.attributes["target_temp_low"], living.attributes["target_temp_high"]) == (71, 78)

    # Austin 2026-11-28 18:03: a placeholder record must not show as `off`.
    austin.details[SECOND] = detail(
        roomTemp=0, spHeat=22, spCool=25, operationMode="unset",
        fanSpeed="unset", airDirection="unset",
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    second = hass.states.get("climate.second_floor")
    assert second.state == "heat_cool"
    assert second.attributes["current_temperature"] == 72

    # Adapter offline: unavailable, and back again.
    austin.details[SECOND] = detail(connected=False)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("climate.second_floor").state == "unavailable"
    austin.details[SECOND] = detail(operationMode="cool")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("climate.second_floor").state == "cool"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_one_failed_poll_keeps_climate_entities_available(
    hass, enable_custom_integrations, austin
):
    """Austin 2026-11-30 04:28: one DNS failure, recovered a minute later."""
    from custom_components.kumo_cloud.api import KumoCloudConnectionError

    entry = await setup(hass, austin)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    austin.zones_errors = [KumoCloudConnectionError("Connection error: DNS")]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is False
    assert hass.states.get("climate.living_and_kitchen").state == "heat_cool"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is True


async def test_rejected_credentials_while_running_start_reauth(
    hass, enable_custom_integrations, austin
):
    entry = await setup(hass, austin)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    austin.zones_errors = [KumoCloudAuthError("Authentication failed")]
    austin.refresh_error = KumoCloudAuthError("Refresh token expired")
    austin.login_error = KumoCloudAuthError("Invalid username or password")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]

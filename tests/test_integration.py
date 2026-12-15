"""The whole integration inside a running Home Assistant, with a fake cloud.

Needs pytest-homeassistant-custom-component (skipped without it): the config
entry is set up for real, entities are registered, and states and service
calls go through Home Assistant's own state machine and service registry.
"""

from __future__ import annotations

import functools
import logging
from unittest.mock import patch

import pytest
import socketio

pytest.importorskip("pytest_homeassistant_custom_component")

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM  # noqa: E402

from custom_components.kumo_cloud.api import KumoCloudAuthError  # noqa: E402
from custom_components.kumo_cloud.const import DOMAIN  # noqa: E402
from custom_components.kumo_cloud.push import KumoCloudPush  # noqa: E402

from .conftest import LIVING, PRIMARY, SECOND, detail, zone  # noqa: E402
from .test_push import Harness, settle  # noqa: E402

ENTITIES = {
    "climate.living_and_kitchen": LIVING,
    "climate.second_floor": SECOND,
    "climate.primary_bedroom": PRIMARY,
}


@pytest.fixture(autouse=True)
def fake_cloud(api):
    """The fake cloud for the whole test: setup, reload, unload and teardown.

    Every KumoCloudAPI built by the integration is this same FakeAPI, and it
    keeps the on_token_update callback it was given.
    """

    def build(hass, on_token_update=None):
        api._on_token_update = on_token_update
        return api

    real_sockets = []

    def no_real_socket(self, *args, **kwargs):
        real_sockets.append(kwargs)
        raise AssertionError("a real Socket.IO client was built in a test")

    harness = Harness()
    api.push_harness = harness
    with (
        patch("custom_components.kumo_cloud.KumoCloudAPI", side_effect=build),
        patch(
            "custom_components.kumo_cloud.KumoCloudPush",
            functools.partial(
                KumoCloudPush, client_factory=harness.factory, sleep=harness.sleep
            ),
        ),
        # On the class itself: KumoCloudPush captured it as a default argument.
        patch.object(socketio.AsyncClient, "__init__", no_real_socket),
    ):
        yield api
    # The push loop swallows connect errors, so check here as well.
    assert real_sockets == [], "a real Socket.IO client was built in a test"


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


async def setup(hass, api, tokens: bool = True) -> MockConfigEntry:
    hass.config.units = US_CUSTOMARY_SYSTEM
    data = {"username": "user@example.com", "password": "pw", "site_id": "site-1"}
    if tokens:
        data |= {"access_token": "stored-access", "refresh_token": "stored-refresh"}
    entry = MockConfigEntry(domain=DOMAIN, title="Kumo Cloud - Example House", data=data)
    entry.add_to_hass(hass)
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


# --- saving rotated tokens ----------------------------------------------------


async def test_rotated_tokens_saved_to_config_entry(hass, enable_custom_integrations, austin):
    entry = await setup(hass, austin)
    austin.next_tokens = ("a-new", "r-new")
    await austin.refresh_access_token()
    await hass.async_block_till_done()
    assert entry.data["access_token"] == "a-new"
    assert entry.data["refresh_token"] == "r-new"
    assert (entry.data["username"], entry.data["password"], entry.data["site_id"]) == (
        "user@example.com", "pw", "site-1",
    )


async def test_token_save_does_not_reload_entry(hass, enable_custom_integrations, austin):
    from custom_components import kumo_cloud

    real_setup = kumo_cloud.async_setup_entry
    setups = []

    async def counting_setup(hass, entry):
        setups.append(entry.entry_id)
        return await real_setup(hass, entry)

    with patch.object(kumo_cloud, "async_setup_entry", counting_setup):
        entry = await setup(hass, austin)
        austin.next_tokens = ("a-new", "r-new")
        await austin.refresh_access_token()
        await hass.async_block_till_done()
    assert setups == [entry.entry_id]
    assert entry.state is ConfigEntryState.LOADED


# --- turn_on memory -----------------------------------------------------------


async def test_memory_survives_entry_reload(hass, enable_custom_integrations, austin):
    entry = await setup(hass, austin)
    await hass.services.async_call(
        "climate", "set_hvac_mode",
        {"entity_id": "climate.living_and_kitchen", "hvac_mode": "heat"},
        blocking=True,
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    austin.details[LIVING] = detail(operationMode="off", power=0)
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_and_kitchen").state == "off"
    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": "climate.living_and_kitchen"}, blocking=True
    )
    assert austin.sent[-1] == (LIVING, {"operationMode": "heat", "spCool": 23.5, "spHeat": 20})
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# --- cloud push ---------------------------------------------------------------


async def test_unload_stops_push(hass, enable_custom_integrations, austin):
    entry = await setup(hass, austin)
    push = hass.data[DOMAIN][entry.entry_id].push
    await settle(lambda: push.connected and not push._sync_tasks)
    client = austin.push_harness.client
    assert push.subscribed == {LIVING, SECOND, PRIMARY}
    task = push._task
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert task.done()
    assert client.disconnected
    assert not push.connected



async def test_home_assistant_stop_closes_the_socket(hass, enable_custom_integrations, austin):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    entry = await setup(hass, austin)
    push = hass.data[DOMAIN][entry.entry_id].push
    await settle(lambda: push.connected and not push._sync_tasks)
    client = austin.push_harness.client
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert client.disconnected
    assert push._task is None



async def test_unload_clears_the_token_callback(hass, enable_custom_integrations, austin):
    """After unload a late token rotation must not write to the removed entry."""
    entry = await setup(hass, austin)
    assert austin._on_token_update is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert austin._on_token_update is None



async def test_old_api_does_not_overwrite_tokens_saved_by_reauth(
    hass, enable_custom_integrations, austin
):
    entry = await setup(hass, austin)
    old_save = austin._on_token_update  # the old API's callback
    # Re-authentication saves its own pair, then reloads the entry.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "access_token": "a-reauth", "refresh_token": "r-reauth"}
    )
    # Before the reload: the old API, still live, refreshes and saves.
    austin.next_tokens = ("a-late", "r-late")
    await austin.refresh_access_token()
    await hass.async_block_till_done()
    assert entry.data["refresh_token"] == "r-reauth"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert austin._on_token_update is not old_save  # the new API's callback
    # A refresh the old API finished late calls its saved callback.
    austin.access_token, austin.refresh_token = "a-old", "r-old"
    old_save()
    await hass.async_block_till_done()
    assert entry.data["refresh_token"] == "r-reauth"
    assert entry.data["access_token"] == "a-reauth"
    # The new API still saves its own rotations.
    austin.next_tokens = ("a-new", "r-new")
    await austin.refresh_access_token()
    await hass.async_block_till_done()
    assert entry.data["refresh_token"] == "r-new"



async def test_first_setup_without_stored_tokens_saves_the_login(
    hass, enable_custom_integrations, austin
):
    austin.next_tokens = ("a-login", "r-login")
    entry = await setup(hass, austin, tokens=False)
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.data["access_token"], entry.data["refresh_token"]) == ("a-login", "r-login")
    austin.next_tokens = ("a-2", "r-2")
    await austin.refresh_access_token()
    await hass.async_block_till_done()
    assert entry.data["refresh_token"] == "r-2"

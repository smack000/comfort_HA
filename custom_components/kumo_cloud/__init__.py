"""The Kumo Cloud integration."""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudConnectionError
from .coordinator import KumoCloudDataUpdateCoordinator, _VersionedLogger
from .const import CONF_SITE_ID, DOMAIN, LOG_VERSION
from .push import KumoCloudPush

_LOGGER = _VersionedLogger(logging.getLogger(__name__))

PLATFORMS: list[Platform] = [Platform.CLIMATE, Platform.SENSOR]

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Kumo Cloud from a config entry."""

    # The refresh token this entry's API last loaded or saved.
    saved = {"refresh_token": entry.data.get("refresh_token")}

    def persist_tokens() -> None:
        """Save each new token pair; the refresh token changes on every refresh.

        No update listener is registered, so this never reloads the entry.
        """
        if entry.data.get("refresh_token") != saved["refresh_token"]:
            # Someone else (re-authentication) saved newer tokens; this API
            # is about to be unloaded and must not overwrite them.
            _LOGGER.debug("Not saving rotated tokens: the entry has newer ones")
            return
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "access_token": api.access_token,
                "refresh_token": api.refresh_token,
            },
        )
        saved["refresh_token"] = api.refresh_token

    # Create API client
    api = KumoCloudAPI(hass, on_token_update=persist_tokens)

    # Initialize with stored tokens if available
    if "access_token" in entry.data:
        api.username = entry.data[CONF_USERNAME]
        api.access_token = entry.data["access_token"]
        api.refresh_token = entry.data["refresh_token"]
        # The stored token's age is not known: refresh it before the first
        # request. With no expiry set it was never refreshed ahead of time,
        # and every request after it lapsed had to fail with 401 first.
        api.token_expires_at = datetime.now()

    try:
        # Try to login or refresh tokens
        if not api.access_token:
            await api.login(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
        else:
            # Verify the token works by making a test request
            try:
                await api.get_account_info()
            except KumoCloudAuthError:
                # Token expired, try to login again
                await api.login(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])

    except KumoCloudAuthError as err:
        raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
    except KumoCloudConnectionError as err:
        raise ConfigEntryNotReady(f"Unable to connect: {err}") from err

    # An old client still finishing a request after unload must not write to
    # an entry that may be gone.
    entry.async_on_unload(lambda: setattr(api, "_on_token_update", None))

    # Create the coordinator
    coordinator = KumoCloudDataUpdateCoordinator(
        hass, api, entry.data[CONF_SITE_ID], config_entry=entry
    )

    # Fetch initial data so we have data when entities are added
    await coordinator.async_config_entry_first_refresh()

    # Store coordinator in hass data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Cloud push complements the poll; setup never waits for or depends on it.
    push = KumoCloudPush(hass, api, coordinator)
    coordinator.push = push
    entry.async_on_unload(push.async_stop)

    # Entries are not unloaded when Home Assistant stops; close the socket then too.
    stop_listener: list[Any] = []

    async def _stop_push(_event: Event) -> None:
        stop_listener.clear()  # fired: Home Assistant has removed it
        await push.async_stop()

    stop_listener.append(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop_push))

    @callback
    def _remove_stop_listener() -> None:
        # Removing a listener that already fired logs an error.
        while stop_listener:
            stop_listener.pop()()

    entry.async_on_unload(_remove_stop_listener)
    push.start()

    _LOGGER.info(
        "Kumo Cloud integration started (log_version=%d, site_id=%s)",
        LOG_VERSION,
        entry.data[CONF_SITE_ID],
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok

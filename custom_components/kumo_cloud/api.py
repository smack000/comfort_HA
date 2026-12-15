"""API client for Kumo Cloud."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from aiohttp import ClientResponseError, ClientTimeout

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    API_BASE_URL,
    API_VERSION,
    API_APP_VERSION,
    TOKEN_REFRESH_INTERVAL,
    TOKEN_EXPIRY_MARGIN,
)

_LOGGER = logging.getLogger(__name__)


class KumoCloudError(HomeAssistantError):
    """Base exception for Kumo Cloud."""


class KumoCloudAuthError(KumoCloudError):
    """Authentication error."""


class KumoCloudConnectionError(KumoCloudError):
    """Connection error."""


class KumoCloudAPI:
    """Kumo Cloud API client."""

    def __init__(
        self, hass: HomeAssistant, on_token_update: Callable[[], None] | None = None
    ) -> None:
        """Initialize the API client.

        on_token_update is called after every new token pair is stored, so the
        caller can save it (the refresh token is replaced on every refresh).
        """
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self.base_url = API_BASE_URL
        self.username: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.token_expires_at: datetime | None = None
        # Serializes token refreshes: the coordinator fires several requests
        # in parallel and each one checks the token first. The refresh token
        # is replaced on every refresh, so two refreshes with the same one
        # must never run side by side.
        self._refresh_lock = asyncio.Lock()
        self._on_token_update = on_token_update
        self._token_generation = 0

    @property
    def token_generation(self) -> int:
        """How many token pairs have been stored; names the token in use."""
        return self._token_generation

    def _store_tokens(self, tokens: Any) -> None:
        """Keep a new token pair, or raise and keep the old one.

        A partial answer must not replace one token of a working pair.
        """
        access = tokens.get("access") if isinstance(tokens, dict) else None
        refresh = tokens.get("refresh") if isinstance(tokens, dict) else None
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
            raise KumoCloudConnectionError("Cloud returned an invalid token pair")
        self.access_token = access
        self.refresh_token = refresh
        self.token_expires_at = datetime.now() + timedelta(seconds=TOKEN_REFRESH_INTERVAL)
        self._token_generation += 1
        if self._on_token_update is not None:
            try:
                self._on_token_update()
            except Exception:  # noqa: BLE001 - saving must not fail a good login
                _LOGGER.warning("Could not save the new Kumo Cloud tokens", exc_info=True)

    async def async_get_access_token(self) -> str:
        """A current access token, refreshed first when it is near expiry."""
        await self._ensure_token_valid()
        if not self.access_token:
            raise KumoCloudAuthError("No access token available")
        return self.access_token

    async def login(self, username: str, password: str) -> dict[str, Any]:
        """Login to Kumo Cloud and return user data."""
        url = f"{self.base_url}/{API_VERSION}/login"
        headers = {
            "x-app-version": API_APP_VERSION,
            "Content-Type": "application/json",
        }
        data = {
            "username": username,
            "password": password,
            "appVersion": API_APP_VERSION,
        }

        try:
            async with asyncio.timeout(30):
                async with self.session.post(
                    url, headers=headers, json=data
                ) as response:
                    if response.status == 403:
                        raise KumoCloudAuthError("Invalid username or password")
                    response.raise_for_status()
                    result = await response.json()

                    self.username = username
                    self._store_tokens(
                        result.get("token") if isinstance(result, dict) else None
                    )

                    return result

        except KumoCloudError:
            # Already classified (e.g. the 403 above). Without this clause the
            # catch-all below turned a wrong password into a connection error,
            # so the config flow said "cannot connect" and setup retried
            # forever instead of asking for new credentials.
            raise
        except asyncio.TimeoutError as err:
            raise KumoCloudConnectionError("Connection timeout") from err
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise KumoCloudAuthError("Invalid credentials") from err
            raise KumoCloudConnectionError(f"HTTP error: {err.status}") from err
        except Exception as err:
            raise KumoCloudConnectionError(f"Unexpected error: {err}") from err

    async def refresh_access_token(self) -> None:
        """Refresh the access token."""
        if not self.refresh_token:
            raise KumoCloudAuthError("No refresh token available")

        url = f"{self.base_url}/{API_VERSION}/refresh"
        headers = {
            "x-app-version": API_APP_VERSION,
            "Content-Type": "application/json",
        }
        data = {"refresh": self.refresh_token}

        try:
            async with asyncio.timeout(30):
                async with self.session.post(
                    url, headers=headers, json=data
                ) as response:
                    if response.status == 401:
                        raise KumoCloudAuthError("Refresh token expired")
                    response.raise_for_status()
                    result = await response.json()

                    self._store_tokens(result)

        except asyncio.TimeoutError as err:
            raise KumoCloudConnectionError("Connection timeout during refresh") from err
        except ClientResponseError as err:
            if err.status == 401:
                raise KumoCloudAuthError("Refresh token expired") from err
            raise KumoCloudConnectionError(
                f"HTTP error during refresh: {err.status}"
            ) from err
        except aiohttp.ClientError as err:
            # DNS failure, refused connection, dropped socket...
            raise KumoCloudConnectionError(
                f"Connection error during refresh: {err}"
            ) from err
        except ValueError as err:
            # A JSON content type with a body that is not JSON.
            raise KumoCloudConnectionError("Invalid response during refresh") from err

    async def _ensure_token_valid(self) -> None:
        """Ensure access token is valid, refresh if needed."""
        if not self.access_token:
            raise KumoCloudAuthError("No access token available")

        if not self._token_needs_refresh():
            return

        async with self._refresh_lock:
            # Another request may have refreshed while we waited for the lock.
            if self._token_needs_refresh():
                await self.refresh_access_token()

    def _token_needs_refresh(self) -> bool:
        """Return True when the access token is at or near its expiry."""
        return bool(
            self.token_expires_at
            and datetime.now() + timedelta(seconds=TOKEN_EXPIRY_MARGIN)
            >= self.token_expires_at
        )

    async def _request(
        self, method: str, endpoint: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make an authenticated request to the API."""
        url = f"{self.base_url}/{API_VERSION}{endpoint}"

        max_retries = 3
        base_delay = 60

        for attempt in range(max_retries + 1):
            # Checked on every attempt, not once: a retry can come minutes
            # after the first try, by which time the token may have expired.
            await self._ensure_token_valid()
            headers = {
                "x-app-version": API_APP_VERSION,
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            }
            try:
                async with asyncio.timeout(30):
                    if method.upper() == "GET":
                        async with self.session.get(url, headers=headers) as response:
                            response.raise_for_status()
                            return await response.json()
                    elif method.upper() == "POST":
                        async with self.session.post(
                            url, headers=headers, json=data
                        ) as response:
                            response.raise_for_status()
                            if response.content_type == "application/json":
                                return await response.json()
                            return {}

            except asyncio.TimeoutError as err:
                if attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    _LOGGER.warning(
                        "Request timeout (attempt %d/%d), retrying in %d seconds",
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise KumoCloudConnectionError("Request timeout") from err
            except ClientResponseError as err:
                if err.status == 401:
                    raise KumoCloudAuthError("Authentication failed") from err
                if err.status == 429 and attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    _LOGGER.warning(
                        "Rate limited (429), retrying in %d seconds (attempt %d/%d)",
                        delay,
                        attempt + 1,
                        max_retries + 1,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise KumoCloudConnectionError(f"HTTP error: {err.status}") from err
            except aiohttp.ClientError as err:
                # DNS failure, refused connection, dropped socket... Not
                # retried here; the coordinator polls again in a minute.
                raise KumoCloudConnectionError(f"Connection error: {err}") from err
            except ValueError as err:
                # A JSON content type with a body that is not JSON.
                raise KumoCloudConnectionError("Invalid response") from err

        raise KumoCloudConnectionError(f"Unsupported HTTP method: {method}")

    async def get_account_info(self) -> dict[str, Any]:
        """Get account information."""
        return await self._request("GET", "/accounts/me")

    async def get_sites(self) -> list[dict[str, Any]]:
        """Get list of sites."""
        return await self._request("GET", "/sites/")

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        """Get list of zones for a site."""
        return await self._request("GET", f"/sites/{site_id}/zones")

    async def get_device_details(self, device_serial: str) -> dict[str, Any]:
        """Get device details."""
        return await self._request("GET", f"/devices/{device_serial}")

    async def get_device_profile(self, device_serial: str) -> list[dict[str, Any]]:
        """Get device profile information."""
        return await self._request("GET", f"/devices/{device_serial}/profile")

    async def get_wireless_sensor(self, device_serial: str) -> dict[str, Any] | None:
        """Get wireless sensor data (battery, temperature, humidity, rssi).

        Returns None if the device has no wireless sensor attached.
        Endpoint: GET /v3/devices/{deviceSerial}/sensor
        """
        try:
            return await self._request("GET", f"/devices/{device_serial}/sensor")
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def get_device_status(self, device_serial: str) -> dict[str, Any] | None:
        """Get device status (firmware version, WiFi signal, router info).

        Endpoint: GET /v3/devices/{deviceSerial}/status
        Returns: firmwareVersion, routerSsid, routerRssi, autoModeDisable,
                 roomTempDisplayOffset, modeHeat, modeDry, cryptoSerial, etc.
        """
        try:
            return await self._request("GET", f"/devices/{device_serial}/status")
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def get_zone_notification_preferences(self, zone_id: str) -> dict[str, Any] | None:
        """Get zone notification preferences (filter reminders, alert settings).

        Endpoint: GET /v3/zones/{zoneId}/notification-preferences
        Returns: filterDirtyReminderInterval, filterDirtyReminderLastSent,
                 sensorLowBattery, sensorSignalLost, lowTemp, highTemp, etc.
        """
        try:
            return await self._request("GET", f"/zones/{zone_id}/notification-preferences")
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def send_command(
        self, device_serial: str, commands: dict[str, Any]
    ) -> dict[str, Any]:
        """Send command to device."""
        data = {"deviceSerial": device_serial, "commands": commands}
        return await self._request("POST", "/devices/send-command", data)

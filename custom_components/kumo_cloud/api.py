"""API client for Kumo Cloud."""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from aiohttp import ClientResponseError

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


class CommandSuperseded(KumoCloudError):
    """A command was not sent: it was no longer wanted when its turn came."""


class KumoCloudRefusedError(KumoCloudConnectionError):
    """The cloud answered 400: it does not take this request, and did nothing with it."""


class KumoCloudUncertainError(KumoCloudConnectionError):
    """A command request failed after it may have reached the cloud.

    A timeout, a dropped connection or an unreadable answer: the cloud may have
    taken the command. Never sent again on its own.
    """


# Requests never sent twice: a command that may have arrived is not replayed.
_NO_REPLAY = frozenset({"/devices/send-command"})

# A command refused with 429 is tried once more after this long, then refused:
# the unit's queue waits behind it, and a command sent minutes late can undo
# what was set meanwhile. Reads keep the long backoff.
COMMAND_RATE_LIMIT_DELAY = 10

# The cloud's clock against ours, from the Date header of its answers.
CLOCK_SAMPLES = 50
CLOCK_MIN_SAMPLES = 3
# A sample from a quick answer is within about 1.5 s of the truth. One further off
# than this from the others means a clock was set: they are of no use any more.
CLOCK_JUMP = 2.0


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
        # Set when the integration shuts down: no retry after that.
        self.closed = False
        self._clock_samples: deque[float] = deque(maxlen=CLOCK_SAMPLES)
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

    @property
    def clock_offset(self) -> float | None:
        """The cloud's clock minus ours in seconds, None until it is known."""
        if len(self._clock_samples) < CLOCK_MIN_SAMPLES:
            return None
        return statistics.median(self._clock_samples)

    def _note_clock(self, response: Any, started: float) -> None:
        """Take a sample from an answer's Date header (whole seconds)."""
        try:
            cloud = parsedate_to_datetime(response.headers["Date"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return
        now = time.time()
        if not 0 <= now - started <= CLOCK_JUMP:
            return  # Too slow to say when the cloud wrote it.
        sample = cloud + 0.5 - (started + now) / 2
        if (
            self._clock_samples
            and abs(sample - statistics.median(self._clock_samples)) > CLOCK_JUMP
        ):
            self._clock_samples.clear()
        self._clock_samples.append(sample)

    async def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        *,
        once: bool = False,
        timeout: float = 30,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """Make an authenticated request to the API.

        `once` gives up at the first timeout or 429 instead of waiting minutes
        to try again: for a read whose caller has its own next step.
        `still_wanted` is asked right before each try, which can be a minute after
        the call: after a new token, or a wait for the rate limit. It may read the unit.
        """
        url = f"{self.base_url}/{API_VERSION}{endpoint}"

        max_retries = 0 if once else 3
        base_delay = 60

        for attempt in range(max_retries + 1):
            # Checked on every attempt, not once: a retry can come minutes
            # after the first try, by which time the token may have expired.
            await self._ensure_token_valid()
            if attempt and self.closed:
                # The integration shut down during the token refresh.
                raise KumoCloudConnectionError("Shut down")
            if still_wanted is not None and not await still_wanted():
                raise CommandSuperseded("No longer wanted")
            headers = {
                "x-app-version": API_APP_VERSION,
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            }
            try:
                started = time.time()
                async with asyncio.timeout(timeout):
                    if method.upper() == "GET":
                        async with self.session.get(url, headers=headers) as response:
                            self._note_clock(response, started)
                            response.raise_for_status()
                            return await response.json()
                    elif method.upper() == "POST":
                        async with self.session.post(
                            url, headers=headers, json=data
                        ) as response:
                            self._note_clock(response, started)
                            response.raise_for_status()
                            if response.content_type == "application/json":
                                return await response.json()
                            return {}

            except asyncio.TimeoutError as err:
                if endpoint in _NO_REPLAY:
                    # The first request may have reached the cloud. Sending it
                    # again minutes later could undo a change made meanwhile.
                    raise KumoCloudUncertainError("Request timeout") from err
                if attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    _LOGGER.warning(
                        "Request timeout (attempt %d/%d), retrying in %d seconds",
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    if self.closed:
                        raise KumoCloudConnectionError("Shut down") from err
                    continue
                raise KumoCloudConnectionError("Request timeout") from err
            except ClientResponseError as err:
                if err.status == 401:
                    raise KumoCloudAuthError("Authentication failed") from err
                if err.status >= 500 and endpoint in _NO_REPLAY:
                    # A server or gateway error can come after the cloud took
                    # the command: it may have arrived.
                    raise KumoCloudUncertainError(f"HTTP error: {err.status}") from err
                command = endpoint in _NO_REPLAY
                if err.status == 429 and attempt < (1 if command else max_retries):
                    delay = (
                        COMMAND_RATE_LIMIT_DELAY if command else base_delay * (2 ** attempt)
                    )
                    _LOGGER.warning(
                        "Rate limited (429), retrying in %d seconds (attempt %d/%d)",
                        delay,
                        attempt + 1,
                        max_retries + 1,
                    )
                    await asyncio.sleep(delay)
                    if self.closed:
                        # The integration shut down during the wait: no new
                        # request, a command least of all.
                        raise KumoCloudConnectionError("Shut down") from err
                    continue
                refused = KumoCloudRefusedError if err.status == 400 else KumoCloudConnectionError
                raise refused(f"HTTP error: {err.status}") from err
            except aiohttp.ClientConnectorError as err:
                # DNS failure, refused connection, TLS: nothing was sent.
                raise KumoCloudConnectionError(f"Connection error: {err}") from err
            except aiohttp.ClientError as err:
                # A dropped socket or a broken answer... Not retried here; the
                # coordinator polls again in a minute. A command may have
                # reached the cloud.
                if endpoint in _NO_REPLAY:
                    raise KumoCloudUncertainError(f"Connection error: {err}") from err
                raise KumoCloudConnectionError(f"Connection error: {err}") from err
            except ValueError as err:
                # A JSON content type with a body that is not JSON. For a
                # command the cloud answered 2xx: it took it, but say so plainly.
                if endpoint in _NO_REPLAY:
                    raise KumoCloudUncertainError("Invalid response") from err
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

    async def get_device_details(
        self, device_serial: str, *, once: bool = False, timeout: float = 30
    ) -> dict[str, Any]:
        """Get device details; `once` and `timeout` as in _request."""
        return await self._request(
            "GET", f"/devices/{device_serial}", once=once, timeout=timeout
        )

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
        self,
        device_serial: str,
        commands: dict[str, Any],
        still_wanted: Callable[[], Awaitable[bool]],
    ) -> dict[str, Any]:
        """Send command to device.

        `still_wanted` is required: it is asked right before each try (see _request),
        and no command may go out without that last look."""
        data = {"deviceSerial": device_serial, "commands": commands}
        return await self._request(
            "POST", "/devices/send-command", data, still_wanted=still_wanted
        )

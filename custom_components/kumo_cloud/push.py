"""Cloud push updates over the Kumo Cloud Socket.IO service.

The Comfort app receives device changes over Socket.IO. This client subscribes
to the same events and merges them into the coordinator's polled data. The
60-second poll keeps running unchanged, so any push failure falls back to it.

Ported from JoeQuantum/comfort_HA e952cd2 (MIT). Changes: a rejected token is
refreshed at most once per token generation and never by a password login
(the poll owns that); one token per connect; Socket.IO does not take over
SIGINT; subscription work is serialized, bound to its connection and stopped
on unload; only "connected"/"disconnected" statuses are applied.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
import json
import logging
from time import monotonic
from typing import Any

import socketio
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import KumoCloudAPI, KumoCloudAuthError
from .const import (
    DEVICE_TELEMETRY_CLOCK_SKEW,
    PUSH_CONNECT_TIMEOUT,
    PUSH_DEVICE_FIELDS,
    PUSH_RECONNECT_MAX,
    PUSH_RECONNECT_MIN,
    SOCKET_URL,
)
from .coordinator import KumoCloudDataUpdateCoordinator, _VersionedLogger

_LOGGER = _VersionedLogger(logging.getLogger(__name__))

DEVICE_UPDATE = "device_update"
DEVICE_STATUS = "device_status_v2"
# connect_error texts that mean the cloud rejected the access token.
_AUTH_HINTS = ("auth", "token", "jwt", "expired", "unauthor", "401")
_STATUS_CONNECTED = {"connected": True, "disconnected": False}
# wait_timeout bounds only the namespace step; this bounds the whole handshake,
# so a server that accepts the socket and never answers cannot stall push.
_HANDSHAKE_TIMEOUT = PUSH_CONNECT_TIMEOUT + 20
# A disconnect, plus one 1 s retry, must fit inside the 10 s Home Assistant
# waits for an unload callback.
_DISCONNECT_TIMEOUT = 5


def _user_id(token: str) -> str | None:
    """Read the account id claim from an access token (not verified)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError, binascii.Error):
        return None
    user_id = claims.get("id") if isinstance(claims, dict) else None
    return None if user_id is None else str(user_id)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed


class KumoCloudPush:
    """Own one Socket.IO connection and reconnect it with backoff."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: KumoCloudAPI,
        coordinator: KumoCloudDataUpdateCoordinator,
        *,
        client_factory: Callable[..., Any] = socketio.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        url: str = SOCKET_URL,
    ) -> None:
        """Initialize the push client; start() connects in the background."""
        self.hass = hass
        self.api = api
        self.coordinator = coordinator
        self._factory = client_factory
        self._sleep = sleep
        self._url = url
        self._client: Any = None
        # Clients being disconnected. No longer current, so their handlers
        # are ignored; async_stop finishes one a cancelled drop left behind.
        self._closing: list[Any] = []
        self._stop_task: asyncio.Future[None] | None = None
        self._connected = False
        self._connected_at = 0.0
        self._disconnected = asyncio.Event()
        self._subscribed: set[str] = set()
        self._account_subscribed = False
        self._last_event_time: dict[tuple[str, str], datetime] = {}
        # The token of the last connect attempt: its generation and account.
        self._token_generation: int | None = None
        self._user: str | None = None
        self._auth_rejected = False
        # The generation already refreshed once for a refused socket.
        self._refresh_tried_generation: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._remove_listener: CALLBACK_TYPE | None = None
        self._sync_lock = asyncio.Lock()
        self._sync_tasks: set[asyncio.Task[None]] = set()
        self.connects = 0
        self.events = 0
        self.last_event: float | None = None
        self._stopped = False

    @property
    def connected(self) -> bool:
        """Return True while the socket is connected."""
        return self._connected

    @property
    def subscribed(self) -> frozenset[str]:
        """Device serials subscribed on the live connection."""
        return frozenset(self._subscribed)

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Connection state without identifiers."""
        return {
            "connected": self._connected,
            "subscribed_devices": len(self._subscribed),
            "connects": self.connects,
            "events": self.events,
            "seconds_since_last_event": (
                None
                if self.last_event is None
                else round(monotonic() - self.last_event)
            ),
        }

    @callback
    def start(self) -> None:
        """Connect in the background; setup never waits for the socket."""
        self._remove_listener = self.coordinator.async_add_listener(
            self._handle_coordinator_update
        )
        self._task = self.hass.async_create_background_task(
            self._run(), "kumo_cloud push"
        )

    async def async_stop(self) -> None:
        """Disconnect and stop reconnecting.

        Unload and Home Assistant stop may both call this; they share one stop,
        so a client is never disconnected twice at once.
        """
        # Set before the stop task first runs: a CONNECT handled in between
        # must not mark a stopping object connected.
        self._stopped = True
        if self._stop_task is None:
            self._stop_task = asyncio.ensure_future(self._async_stop())
        await asyncio.shield(self._stop_task)

    async def _async_stop(self) -> None:
        # Handlers of the socket's own read loop check this: a CONNECT that
        # lands while stopping must not mark a stopped object connected.
        self._stopped = True
        if self._remove_listener:
            self._remove_listener()
            self._remove_listener = None
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})
        syncs = set(self._sync_tasks)
        for sync in syncs:
            sync.cancel()
        if syncs:
            await asyncio.wait(syncs)
        # Also finishes a disconnect that the cancelled task left half done.
        await self._drop_client()

    async def _run(self) -> None:
        """Connect, wait for a disconnect, back off, repeat."""
        delay = PUSH_RECONNECT_MIN
        while True:
            try:
                await self._connect()
            except KumoCloudAuthError:
                # The poll owns logging in again; retry once it has new tokens.
                _LOGGER.debug("Cloud push waiting for authentication")
            except Exception as err:  # noqa: BLE001 - the poll is the fallback
                _LOGGER.debug("Cloud push connect failed: %s", type(err).__name__)
            else:
                await self._disconnected.wait()
                if monotonic() - self._connected_at >= PUSH_RECONNECT_MAX:
                    delay = PUSH_RECONNECT_MIN
            await self._drop_client()
            if self._auth_rejected:
                await self._refresh_rejected_token()
            await self._sleep(delay)
            delay = min(delay * 2, PUSH_RECONNECT_MAX)

    async def _refresh_rejected_token(self) -> None:
        """Refresh the token the socket refused, once per token generation.

        A token the cloud keeps refusing is not refreshed again until a
        connect succeeds or the token changes (a poll, a command, or the
        refresh before expiry). Never a password login: the poll does that,
        and starts Home Assistant's re-authentication if it fails.
        """
        self._auth_rejected = False
        generation = self._token_generation
        if generation is None or generation == self._refresh_tried_generation:
            return
        self._refresh_tried_generation = generation
        try:
            refreshed = await self.coordinator.async_refresh_token_if_current(generation)
        except Exception as err:  # noqa: BLE001 - never let the push task die
            _LOGGER.debug("Cloud push token refresh failed: %s", type(err).__name__)
            return
        if refreshed:
            # The token this refresh produced counts as tried too: otherwise a
            # socket that refuses every token would get a refresh every cycle.
            # A token someone else produced meanwhile is not marked.
            self._refresh_tried_generation = self.api.token_generation

    async def _connect(self) -> None:
        # A token near expiry is refreshed by async_get_access_token. If that
        # already failed for this token, wait for the poll rather than POST
        # /refresh again on every reconnect.
        if (
            self.api._token_needs_refresh()
            and self.api.token_generation == self._refresh_tried_generation
        ):
            raise KumoCloudAuthError("Waiting for the poll to renew the token")
        # One token for the whole handshake and the account subscription.
        try:
            token = await self.api.async_get_access_token()
        except Exception:
            # Whatever the refresh failed with, it is not retried on this token.
            self._refresh_tried_generation = self.api.token_generation
            raise
        self._token_generation = self.api.token_generation
        self._user = _user_id(token)
        client = self._factory(
            reconnection=False,
            logger=False,
            engineio_logger=False,
            # python-socketio otherwise replaces Home Assistant's SIGINT handler.
            handle_sigint=False,
        )
        self._register(client)
        self._client = client
        self._disconnected.clear()
        async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
            await client.connect(
                self._url,
                headers={"Authorization": f"Bearer {token}"},
                auth={"token": token},
                transports=["websocket", "polling"],
                wait_timeout=PUSH_CONNECT_TIMEOUT,
            )
        # python-socketio sends no disconnect event if the transport closed
        # before connect() returned; waiting for one would wait forever.
        eio = getattr(client, "eio", None)
        if eio is not None and getattr(eio, "state", "connected") != "connected":
            raise ConnectionError("Transport closed during the handshake")
        # Only a completed connect shows the token works: then a later
        # rejection may refresh it again.
        self._refresh_tried_generation = None

    async def _drop_client(self) -> None:
        # Retired before the await: a CONNECT its read loop still delivers
        # must not mark it connected again.
        if self._client is not None:
            self._closing.append(self._client)
            self._client = None
        self._connected = False
        self._subscribed.clear()
        self._account_subscribed = False
        while self._closing:
            client = self._closing[0]
            try:
                async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                    await client.disconnect()
            except asyncio.CancelledError:
                # Left in _closing: async_stop finishes the disconnect.
                raise
            except TimeoutError:
                # engineio stopped halfway, with its HTTP session still open; a
                # second call goes straight to closing it.
                _LOGGER.debug("Cloud push disconnect timed out")
                try:
                    async with asyncio.timeout(1):
                        await client.disconnect()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - already giving the client up
                    pass
            except Exception as err:  # noqa: BLE001 - already giving the client up
                _LOGGER.debug("Cloud push disconnect failed: %s", type(err).__name__)
            if client in self._closing:
                self._closing.remove(client)

    def _register(self, client: Any) -> None:
        async def on_connect() -> None:
            if client is self._client and not self._stopped:
                self._on_connect(client)

        async def on_disconnect(*_: Any) -> None:
            if client is self._client and not self._stopped:
                self._on_disconnect()

        async def on_connect_error(data: Any = None, *_: Any) -> None:
            if client is self._client and not self._stopped:
                was_connected = self._connected
                self._on_connect_error(data)
                if was_connected:
                    # python-socketio marks itself disconnected and sends no
                    # disconnect event after this; without it push would wait
                    # for one forever.
                    self._on_disconnect()

        def handler(event: str) -> Callable[..., Awaitable[None]]:
            async def handle(payload: Any = None, *_: Any) -> None:
                if client is self._client and not self._stopped:
                    self._on_event(event, payload)

            return handle

        client.on("connect", on_connect)
        client.on("disconnect", on_disconnect)
        client.on("connect_error", on_connect_error)
        client.on(DEVICE_UPDATE, handler(DEVICE_UPDATE))
        client.on(DEVICE_STATUS, handler(DEVICE_STATUS))

    def _on_connect(self, client: Any) -> None:
        _LOGGER.debug("Cloud push connected")
        self._connected = True
        self._connected_at = monotonic()
        self.connects += 1
        self._subscribed.clear()
        # Order events afresh on each connection, so an event with a bad date
        # never blocks a unit's later events for good.
        self._last_event_time.clear()
        self._account_subscribed = False
        self._start_sync(client)

    def _on_disconnect(self) -> None:
        _LOGGER.debug("Cloud push disconnected")
        self._connected = False
        self._subscribed.clear()
        self._account_subscribed = False
        self._disconnected.set()

    def _on_connect_error(self, data: Any) -> None:
        text = str(data).lower()
        if any(hint in text for hint in _AUTH_HINTS):
            self._auth_rejected = True
        _LOGGER.debug(
            "Cloud push connect error: %s",
            "authentication" if self._auth_rejected else "connection",
        )

    def _on_event(self, event: str, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        serial = payload.get("deviceSerial")
        if not isinstance(serial, str) or serial not in self._subscribed:
            return

        # Events carry the cloud's send time. Drop one older than the last
        # applied event of the same kind for this device.
        sent = _parse_time(payload.get("date"))
        key = (serial, event)
        last = self._last_event_time.get(key)
        if sent is not None and last is not None and sent < last:
            _LOGGER.debug("Ignoring out-of-order %s for %s", event, serial)
            return

        if event == DEVICE_STATUS:
            status = payload.get("status")
            connected = _STATUS_CONNECTED.get(status) if isinstance(status, str) else None
            changes = {} if connected is None else {"connected": connected}
        else:
            changes = {
                key: payload[key]
                for key in PUSH_DEVICE_FIELDS
                if payload.get(key) is not None
            }
        self.events += 1
        self.last_event = monotonic()
        if self.coordinator.apply_push_update(serial, changes, sent):
            _LOGGER.debug("Applied %s %s for %s", event, sorted(changes), serial)
            # Only an applied event orders later ones: an ignored status or an
            # empty update must not block them. Cloud dates are compared only
            # with cloud dates. One further ahead of our clock than the allowed
            # skew is not trusted to order later events, so a bad date cannot
            # block them.
            if sent is not None and (
                (sent - dt_util.utcnow()).total_seconds() <= DEVICE_TELEMETRY_CLOCK_SKEW
            ):
                self._last_event_time[key] = sent

    def _wanted(self) -> set[str]:
        # Every adapter in the last zone list, including one whose detail
        # read just failed: a failed poll must not drop its subscription.
        return set(self.coordinator.devices)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow devices added or removed by a poll, and retry failed sends."""
        if not self._connected:
            return
        if self._wanted() != self._subscribed or not self._account_subscribed:
            self._start_sync(self._client)

    @callback
    def _start_sync(self, client: Any) -> None:
        if client is None or self._stopped:
            return
        task = self.hass.async_create_background_task(
            self._sync_subscriptions(client), "kumo_cloud push subscriptions"
        )
        self._sync_tasks.add(task)
        task.add_done_callback(self._sync_tasks.discard)

    def _current(self, client: Any) -> bool:
        return client is self._client and self._connected

    async def _sync_subscriptions(self, client: Any) -> None:
        """Subscribe what is missing on `client`; a failed send is retried later.

        One sync at a time, and each stops as soon as its connection is gone,
        so an old sync never touches a newer connection.
        """
        async with self._sync_lock:
            if not self._current(client):
                return
            if not self._account_subscribed:
                # A token without an account id has nothing to subscribe.
                subscribed = not self._user or await self._emit(
                    client, "subscribe", ("", self._user)
                )
                if not self._current(client):
                    return
                self._account_subscribed = subscribed
            wanted = self._wanted()
            for serial in sorted(self._subscribed - wanted):
                self._subscribed.discard(serial)
                self._last_event_time.pop((serial, DEVICE_UPDATE), None)
                self._last_event_time.pop((serial, DEVICE_STATUS), None)
                await self._emit(client, "unsubscribe", serial)
                if not self._current(client):
                    return
            for serial in sorted(wanted - self._subscribed):
                if not self._current(client):
                    return
                # Claimed first, so its events are taken while subscribing.
                self._subscribed.add(serial)
                for event, data in (
                    ("subscribe", serial),
                    (DEVICE_STATUS, serial),
                    # Ask the adapter for its current state, as the app does on open.
                    ("force_adapter_request", (serial, "iuStatus")),
                ):
                    sent = await self._emit(client, event, data)
                    if not self._current(client):
                        return
                    if not sent:
                        self._subscribed.discard(serial)
                        break

    async def _emit(self, client: Any, event: str, data: Any) -> bool:
        try:
            await client.emit(event, data)
        except Exception as err:  # noqa: BLE001 - the poll is the fallback
            _LOGGER.debug("Cloud push emit %s failed: %s", event, type(err).__name__)
            return False
        return True

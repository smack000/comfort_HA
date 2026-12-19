"""Cloud push over Socket.IO, with a fake client and the fake cloud.

The harness is ported from JoeQuantum/comfort_HA e952cd2 tests/test_push.py
(MIT) onto this repository's FakeAPI and coordinator fixtures.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import base64
from datetime import timedelta
import json
from typing import Any

import pytest
import pytest_asyncio
from socketio.exceptions import ConnectionError as SocketConnectionError

from homeassistant.components.climate import HVACMode
from homeassistant.util import dt as dt_util

from custom_components.kumo_cloud import push as push_module
from custom_components.kumo_cloud.api import KumoCloudConnectionError
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.coordinator import IN_FLIGHT, QUEUED, KumoCloudDevice
from custom_components.kumo_cloud.push import DEVICE_STATUS, KumoCloudPush

from .conftest import LIVING, SECOND, detail


def jwt(user_id: str = "user-1", tag: str = "a") -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"id": user_id}).encode()).decode()
    return f"header.{claims.rstrip('=')}.sig-{tag}"


def stamp(seconds: float = 0) -> str:
    return (dt_util.utcnow() + timedelta(seconds=seconds)).isoformat()


class FakeClient:
    """Stands in for socketio.AsyncClient; outcomes come from the test."""

    def __init__(self, harness: Harness, **kwargs: Any) -> None:
        self.harness = harness
        self.kwargs = kwargs
        self.handlers: dict[str, Any] = {}
        self.emitted: list[tuple[str, Any]] = []
        self.headers: Any = None
        self.auth: Any = None
        self.disconnected = False
        self.disconnects = 0
        harness.clients.append(self)

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def connect(self, url, *, headers, auth, transports, wait_timeout) -> None:
        self.headers, self.auth = headers, auth
        outcome = self.harness.outcomes.pop(0) if self.harness.outcomes else "ok"
        if outcome == "hang":  # accepted, never answered
            await asyncio.Event().wait()
        if outcome == "dropped":  # namespace connected, transport gone before return
            await self.handlers["connect"]()
            self.eio = SimpleNamespace(state="disconnected")
            return
        if outcome == "ok":
            self.eio = SimpleNamespace(state="connected")  # as engineio sets it
            await self.handlers["connect"]()
            return
        await self.handlers["connect_error"]({"message": outcome})
        raise SocketConnectionError(outcome)

    async def emit(self, event: str, data: Any) -> None:
        await asyncio.sleep(0)  # a real send yields to the loop
        if self.harness.emit_gate is not None:
            await self.harness.emit_gate.wait()
        if (event, data) in self.harness.emit_failures:
            raise ConnectionResetError(event)
        self.emitted.append((event, data))

    async def disconnect(self) -> None:
        self.disconnects += 1
        if self.harness.disconnect_hangs_once and self.disconnects == 1:
            await asyncio.Event().wait()
        if self.harness.disconnect_gate is not None:
            await self.harness.disconnect_gate.wait()
        self.disconnected = True

    async def fire(self, event: str, payload: Any) -> None:
        await self.handlers[event](payload)

    async def drop(self) -> None:
        await self.handlers["disconnect"]("transport close")


class Harness:
    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.outcomes: list[str] = []
        self.emit_failures: set[tuple[str, Any]] = set()
        self.emit_gate: asyncio.Event | None = None
        self.disconnect_gate: asyncio.Event | None = None
        self.disconnect_hangs_once = False
        self.delays: list[float] = []
        self.ticks = asyncio.Semaphore(0)

    def factory(self, **kwargs: Any) -> FakeClient:
        return FakeClient(self, **kwargs)

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        await self.ticks.acquire()

    @property
    def client(self) -> FakeClient:
        return self.clients[-1]


async def settle(check=lambda: True) -> None:
    for _ in range(300):
        await asyncio.sleep(0)
        if check():
            return
    raise AssertionError("condition not reached")


async def poll(coordinator) -> None:
    coordinator.data = await coordinator._async_update_data()


@pytest.fixture
def harness() -> Harness:
    return Harness()


@pytest_asyncio.fixture
async def push(lite_hass, api, coordinator, harness):
    api.access_token = jwt()
    await poll(coordinator)
    instance = KumoCloudPush(
        lite_hass, api, coordinator, client_factory=harness.factory, sleep=harness.sleep
    )
    coordinator.push = instance
    yield instance
    await instance.async_stop()


async def start(push, harness) -> None:
    push.start()
    await settle(lambda: (push.connected and not push._sync_tasks) or harness.delays)


async def update(harness, **changes: Any) -> None:
    payload = {"deviceSerial": LIVING, "date": stamp(), **changes}
    await harness.client.fire("device_update", payload)


def climate(lite_hass, coordinator) -> KumoCloudClimate:
    entity = KumoCloudClimate(KumoCloudDevice(coordinator, "zone-091F", LIVING))
    entity.hass = lite_hass
    return entity


# --- connecting and subscribing ------------------------------------------------


async def test_connect_subscribes_account_then_each_device(push, harness):
    await start(push, harness)
    assert push.connected
    client = harness.client
    assert client.emitted == [
        ("subscribe", ("", "user-1")),
        ("subscribe", LIVING),
        ("device_status_v2", LIVING),
        ("force_adapter_request", (LIVING, "iuStatus")),
    ]
    assert client.kwargs["reconnection"] is False
    assert client.kwargs["handle_sigint"] is False


async def test_one_token_for_the_whole_handshake(push, harness, api):
    harness.emit_gate = asyncio.Event()
    push.start()
    await settle(lambda: push.connected and push._sync_tasks)
    token = jwt()
    assert harness.client.headers == {"Authorization": f"Bearer {token}"}
    assert harness.client.auth == {"token": token}
    # Rotated while the account subscription is still being sent: the account
    # subscribed is the one of the token the socket connected with.
    api.access_token = jwt("someone-else")
    harness.emit_gate.set()
    await settle(lambda: not push._sync_tasks)
    assert harness.client.emitted[0] == ("subscribe", ("", "user-1"))


# --- merging pushed values ------------------------------------------------------


async def test_device_update_merges_and_notifies(push, harness, api, coordinator):
    await start(push, harness)
    notified = []
    coordinator.async_add_listener(lambda: notified.append(True))
    requests = api.detail_requests
    await update(harness, roomTemp=22.5)
    assert coordinator.devices[LIVING]["roomTemp"] == 22.5
    assert notified
    assert api.detail_requests == requests


async def test_push_before_first_read_is_ignored(coordinator):
    assert coordinator.apply_push_update(LIVING, {"roomTemp": 22.5}) is False
    assert coordinator.devices == {}
    # A failed first read leaves an empty record: still no baseline.
    coordinator.devices[LIVING] = {}
    assert coordinator.apply_push_update(LIVING, {"roomTemp": 22.5}) is False
    assert coordinator.devices[LIVING] == {}


async def test_push_for_unsubscribed_serial_is_ignored(push, harness, coordinator):
    await start(push, harness)
    # Polled, so the coordinator would take it; not subscribed (yet).
    coordinator.devices[SECOND] = detail(roomTemp=20)
    notified = []
    coordinator.async_add_listener(lambda: notified.append(True))
    await harness.client.fire(
        "device_update", {"deviceSerial": SECOND, "date": stamp(), "roomTemp": 30}
    )
    assert coordinator.devices[SECOND]["roomTemp"] == 20
    assert notified == []


async def test_out_of_order_event_is_dropped(push, harness, coordinator):
    await start(push, harness)
    await harness.client.fire(
        "device_update",
        {"deviceSerial": LIVING, "date": stamp(), "roomTemp": 22, "updatedAt": stamp(-60)},
    )
    # Sent earlier, arriving later. Its updatedAt is newer, so only the push's
    # own ordering by send time can drop it.
    await harness.client.fire(
        "device_update",
        {"deviceSerial": LIVING, "date": stamp(-5), "roomTemp": 23, "updatedAt": stamp(-30)},
    )
    assert coordinator.devices[LIVING]["roomTemp"] == 22


async def test_null_fields_do_not_replace_polled_values(push, harness, coordinator):
    await start(push, harness)
    await update(harness, humidity=None, roomTemp=22)
    assert coordinator.devices[LIVING]["humidity"] == 45
    assert coordinator.devices[LIVING]["roomTemp"] == 22


async def test_pushed_placeholder_keeps_previous_values(
    push, harness, coordinator, lite_hass
):
    await start(push, harness)
    entity = climate(lite_hass, coordinator)
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    await update(harness, operationMode="unset", fanSpeed="unset", roomTemp=0, spCool=24)
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert coordinator.devices[LIVING]["roomTemp"] == 21.5  # not the placeholder 0
    assert coordinator.devices[LIVING]["fanSpeed"] == "auto"
    assert coordinator.devices[LIVING]["spCool"] == 24  # a real field still applies


async def test_stale_push_does_not_override_newer_read(push, harness, api, coordinator):
    api.details = {LIVING: detail(spCool=23.5, updatedAt=stamp(-60))}
    await poll(coordinator)
    await start(push, harness)
    await update(harness, spCool=26, updatedAt=stamp(-600))
    assert coordinator.devices[LIVING]["spCool"] == 23.5


async def test_poll_started_before_push_does_not_roll_back_pushed_value(
    push, harness, api, coordinator
):
    api.details = {LIVING: detail(spCool=23.5, updatedAt=stamp(-600))}
    await poll(coordinator)
    await start(push, harness)
    gate = asyncio.Event()
    api.detail_gates = [gate]
    slow_poll = asyncio.ensure_future(coordinator._async_update_data())
    await settle(lambda: api.detail_gates == [])
    await update(harness, spCool=24)
    gate.set()
    await slow_poll
    assert coordinator.devices[LIVING]["spCool"] == 24


async def test_pushed_date_ahead_of_our_clock_is_clamped(push, harness, api, coordinator):
    """A cloud clock running ahead must not make a later read look older."""
    await start(push, harness)
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(120), "spCool": 24}
    )
    api.details = {LIVING: detail(spCool=25)}
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spCool"] == 25


async def test_status_disconnected_sets_connected_false(push, harness, api, coordinator):
    api.details = {LIVING: detail(updatedAt=stamp(-60))}
    await poll(coordinator)
    await start(push, harness)
    await harness.client.fire(
        "device_status_v2", {"deviceSerial": LIVING, "date": stamp(), "status": "disconnected"}
    )
    assert coordinator.devices[LIVING]["connected"] is False
    device = KumoCloudDevice(coordinator, "zone-091F", LIVING)
    # The record is from before the drop: not a report (1.5.0; was available,
    # its telemetry being 60 s old).
    assert device.available is False
    # A report after the drop, through the socket: available again.
    await update(harness, roomTemp=22, updatedAt=stamp(-2))
    assert device.available is True


async def test_unknown_status_is_ignored(push, harness, coordinator):
    await start(push, harness)
    await harness.client.fire(
        "device_status_v2", {"deviceSerial": LIVING, "date": stamp(), "status": "rebooting"}
    )
    assert coordinator.devices[LIVING]["connected"] is True


# --- pushes and pending commands ------------------------------------------------


async def test_push_never_clears_a_sent_command(push, harness, api, coordinator, fast_sleep):
    """Only a read clears a command, as in v1.3.3. A lagging read can follow a
    push; with the command cleared, nothing would cover its old value."""
    api.details[LIVING]["updatedAt"] = stamp(-120)
    await start(push, harness)
    await coordinator.async_send(LIVING, {"spCool": 24})
    assert coordinator.pending.get(LIVING)  # the readback still showed 23.5
    await update(harness, spCool=24, updatedAt=stamp())  # a full event
    await update(harness, spCool=24)  # a short event, no updatedAt
    assert coordinator.pending.get(LIVING)
    # A lagging read: the command still shows.
    await poll(coordinator)
    assert coordinator.pending.get(LIVING)
    assert coordinator.device_state(LIVING)["spCool"] == 24
    # The cloud returns it now: that read clears it.
    api.details[LIVING].update(spCool=24, updatedAt=stamp())
    await poll(coordinator)
    assert coordinator.pending.get(LIVING, []) == []
    assert coordinator.device_state(LIVING)["spCool"] == 24


async def test_failed_read_does_not_clear_a_command_a_push_showed(
    push, harness, api, coordinator, fast_sleep
):
    await start(push, harness)
    await coordinator.async_send(LIVING, {"spCool": 24})
    await update(harness, spCool=24)
    api.details[LIVING] = KumoCloudConnectionError("Connection error")
    await poll(coordinator)  # keeps the held record, which has the pushed 24
    assert coordinator.pending.get(LIVING)
    api.details[LIVING] = detail()  # lagging: still 23.5
    await poll(coordinator)
    assert coordinator.device_state(LIVING)["spCool"] == 24


async def test_read_in_flight_keeps_pushed_value_but_does_not_clear(
    push, harness, api, coordinator, fast_sleep
):
    await start(push, harness)
    await coordinator.async_send(LIVING, {"spCool": 24})
    gate = asyncio.Event()
    api.detail_gates.append(gate)
    before = api.detail_requests
    reading = asyncio.ensure_future(poll(coordinator))
    await settle(lambda: api.detail_requests > before)
    await update(harness, spCool=24)  # arrives while the read (23.5) is out
    gate.set()
    await reading
    assert coordinator.devices[LIVING]["spCool"] == 24  # newer push kept
    assert coordinator.pending.get(LIVING)  # but the read did not show it
    await poll(coordinator)  # lagging again
    assert coordinator.device_state(LIVING)["spCool"] == 24


async def test_push_during_in_flight_command_keeps_it_pending(
    push, harness, api, coordinator, lite_hass, fast_sleep
):
    await start(push, harness)
    entity = climate(lite_hass, coordinator)
    api.send_gate = asyncio.Event()
    first = asyncio.ensure_future(coordinator.async_send(LIVING, {"spCool": 25}))
    await settle(lambda: coordinator.pending.get(LIVING) and coordinator.pending[LIVING][0].state == IN_FLIGHT)
    second = asyncio.ensure_future(coordinator.async_send(LIVING, {"spHeat": 18}))
    await settle(lambda: len(coordinator.pending.get(LIVING, [])) == 2)
    assert coordinator.pending[LIVING][1].state == QUEUED

    # Other fields, the commanded key with its old value, then with the
    # commanded values: nothing the cloud has not accepted is cleared.
    await update(harness, roomTemp=22)
    await update(harness, spCool=23.5)
    # The old value pushed: the commanded one is still what is shown.
    assert coordinator.device_state(LIVING)["spCool"] == 25
    assert entity.target_temperature_high == 77
    await update(harness, spCool=25, spHeat=18)
    assert [c.commands for c in coordinator.pending[LIVING]] == [{"spCool": 25}, {"spHeat": 18}]
    assert coordinator.device_state(LIVING)["spCool"] == 25
    assert entity.target_temperature_high == 77  # 25 C, the commanded value

    api.send_gate.set()
    await first
    await second
    # Accepted now; the readback (spCool 23.5 in the fake cloud) did not show
    # them, so they wait for a report that does.
    assert coordinator.pending.get(LIVING)
    await update(harness, spCool=25, spHeat=18, updatedAt=stamp())
    assert coordinator.pending.get(LIVING)  # a push never clears
    api.details[LIVING].update(spCool=25, spHeat=18)
    await poll(coordinator)
    assert coordinator.pending.get(LIVING, []) == []


# --- re-authentication and reconnects -------------------------------------------


async def test_rejected_token_refreshes_once_then_reconnects(push, harness, api):
    harness.outcomes = ["jwt expired"]
    await start(push, harness)
    assert harness.delays == [2]
    assert api.calls.count("refresh") == 1
    assert not [c for c in api.calls if c.startswith("login")]
    harness.ticks.release()
    await settle(lambda: push.connected)
    assert len(harness.clients) == 2


async def test_refresh_skipped_when_token_already_changed(api, coordinator):
    generation = api.token_generation
    api.token_generation += 1  # a poll or a command refreshed meanwhile
    await coordinator.async_refresh_token_if_current(generation)
    assert "refresh" not in api.calls


async def test_persistent_socket_rejection_does_not_refresh_every_cycle(push, harness, api):
    harness.outcomes = ["jwt expired"] * 4
    await start(push, harness)
    for _ in range(3):
        harness.ticks.release()
        await settle(lambda n=len(harness.delays): len(harness.delays) > n)
    assert len(harness.delays) == 4
    assert api.calls.count("refresh") == 1


async def test_failed_refresh_is_not_retried_for_same_generation(push, harness, api):
    api.refresh_error = KumoCloudConnectionError("Connection error during refresh")
    harness.outcomes = ["jwt expired"] * 3
    await start(push, harness)
    for _ in range(2):
        harness.ticks.release()
        await settle(lambda n=len(harness.delays): len(harness.delays) > n)
    assert api.calls.count("refresh") == 1
    # A new token from elsewhere allows one more try.
    api.refresh_error = None
    api.token_generation += 1
    harness.outcomes = ["jwt expired"]
    harness.ticks.release()
    await settle(lambda: len(harness.delays) == 4)
    assert api.calls.count("refresh") == 2


async def test_reconnect_backoff_doubles_to_60(push, harness):
    harness.outcomes = ["boom"] * 7
    await start(push, harness)
    for _ in range(6):
        harness.ticks.release()
        await settle(lambda n=len(harness.delays): len(harness.delays) > n)
    assert harness.delays == [2, 4, 8, 16, 32, 60, 60]


async def test_backoff_resets_after_stable_connection(push, harness, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(push_module, "monotonic", lambda: now[0])
    harness.outcomes = ["boom", "boom", "ok"]
    await start(push, harness)
    harness.ticks.release()
    await settle(lambda: len(harness.delays) == 2)
    harness.ticks.release()
    await settle(lambda: push.connected)
    now[0] += 60
    await harness.client.drop()
    await settle(lambda: len(harness.delays) == 3)
    assert harness.delays == [2, 4, 2]


async def test_emit_failure_is_retried_on_next_poll(push, harness, coordinator):
    harness.emit_failures = {("subscribe", LIVING)}
    await start(push, harness)
    await settle(lambda: not push._sync_tasks)
    assert LIVING not in push.subscribed
    harness.emit_failures = set()
    await poll(coordinator)
    coordinator.async_update_listeners()
    await settle(lambda: LIVING in push.subscribed)


async def test_poll_keeps_schedule_while_push_connected(push, harness, api, coordinator):
    await start(push, harness)
    handle = coordinator._unsub_refresh
    assert handle is not None  # the poll is scheduled
    zones = api.calls.count("get_zones")
    for temp in (22, 22.5, 23):
        await update(harness, roomTemp=temp)
    assert coordinator._unsub_refresh is handle
    assert api.calls.count("get_zones") == zones


# --- stopping -------------------------------------------------------------------


async def test_stop_disconnects_and_cancels(push, harness):
    await start(push, harness)
    client = harness.client
    await push.async_stop()
    assert client.disconnected
    assert push._task is None
    await settle()
    assert len(harness.clients) == 1  # no reconnect


async def test_stop_while_emit_blocked(push, harness):
    harness.emit_gate = asyncio.Event()
    push.start()
    await settle(lambda: push.connected and push._sync_tasks)
    client = harness.client
    await push.async_stop()
    assert client.disconnected
    assert not push._sync_tasks


async def test_old_sync_does_not_touch_new_connection(push, harness):
    harness.emit_gate = asyncio.Event()
    push.start()
    await settle(lambda: push.connected and push._sync_tasks)
    old = harness.client
    await old.drop()  # the socket goes; the old sync is still waiting on emit
    await settle(lambda: harness.delays)
    harness.ticks.release()
    await settle(lambda: len(harness.clients) == 2 and push.connected)
    new = harness.client
    harness.emit_gate.set()
    await settle(lambda: LIVING in push.subscribed and not push._sync_tasks)
    assert new.emitted == [
        ("subscribe", ("", "user-1")),
        ("subscribe", LIVING),
        ("device_status_v2", LIVING),
        ("force_adapter_request", (LIVING, "iuStatus")),
    ]
    assert len(old.emitted) <= 1  # at most the send that was already out


async def test_token_rotated_elsewhere_is_not_marked_tried(push, harness, api, coordinator):
    """A poll's refresh while push waited for the lock leaves the new token untried."""
    harness.outcomes = ["jwt expired"]
    real = coordinator.async_refresh_token_if_current

    async def poll_refreshed_first(generation):
        api.token_generation += 1  # the poll got the lock first
        return await real(generation)

    coordinator.async_refresh_token_if_current = poll_refreshed_first
    await start(push, harness)
    assert "refresh" not in api.calls
    # The new token is refused too: push may refresh it once.
    coordinator.async_refresh_token_if_current = real
    harness.outcomes = ["jwt expired"]
    harness.ticks.release()
    await settle(lambda: len(harness.delays) == 2)
    assert api.calls.count("refresh") == 1


async def test_disconnect_during_device_subscribe_stops_the_sync(push, harness):
    """No more sends on a retired client once it drops mid-subscribe."""
    harness.emit_gate = asyncio.Event()
    push.start()
    await settle(lambda: push.connected and push._sync_tasks)
    old = harness.client
    harness.emit_gate.set()
    await settle(lambda: ("subscribe", LIVING) in old.emitted or len(old.emitted) >= 2)
    harness.emit_gate.clear()
    await settle(lambda: ("subscribe", LIVING) in old.emitted)
    await old.drop()
    harness.emit_gate.set()
    await settle(lambda: not push._sync_tasks)
    assert ("force_adapter_request", (LIVING, "iuStatus")) not in old.emitted


async def test_far_future_event_date_does_not_block_later_events(push, harness, coordinator):
    await start(push, harness)
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(3600), "roomTemp": 22}
    )
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(), "roomTemp": 23}
    )
    assert coordinator.devices[LIVING]["roomTemp"] == 23


async def test_reconnect_orders_events_afresh(push, harness, coordinator):
    await start(push, harness)
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(), "roomTemp": 22}
    )
    await harness.client.drop()
    await settle(lambda: harness.delays)
    harness.ticks.release()
    await settle(lambda: len(harness.clients) == 2 and push.connected and not push._sync_tasks)
    # Dated before the first connection's event, but a newer record: only a
    # watermark left over from that connection would drop it.
    await harness.client.fire(
        "device_update",
        {"deviceSerial": LIVING, "date": stamp(-30), "roomTemp": 23, "updatedAt": stamp()},
    )
    assert coordinator.devices[LIVING]["roomTemp"] == 23


async def test_failed_pre_expiry_refresh_is_not_retried_every_cycle(push, harness, api):
    """async_get_access_token refreshes a token near expiry; once that failed,
    push waits for the poll instead of POSTing /refresh on every reconnect."""
    api.token_needs_refresh = True
    api.access_token_error = KumoCloudConnectionError("Connection error during refresh")
    await start(push, harness)
    for _ in range(3):
        harness.ticks.release()
        await settle(lambda n=len(harness.delays): len(harness.delays) > n)
    assert api.calls.count("get_access_token") == 1
    # The poll renews the token: push connects again.
    api.token_needs_refresh = False
    api.access_token_error = None
    api.token_generation += 1
    harness.ticks.release()
    await settle(lambda: push.connected)


async def test_connect_after_stop_is_ignored(push, harness):
    await start(push, harness)
    client = harness.client
    push._connected = False
    stopping = asyncio.ensure_future(push.async_stop())
    await asyncio.sleep(0)  # async_stop ran; its stop task has not started yet
    await client.handlers["connect"]()  # a CONNECT handled in between
    assert not push.connected
    assert not push._sync_tasks
    await stopping


async def test_ignored_status_does_not_block_an_older_one(push, harness, coordinator):
    await start(push, harness)
    # Both sent after the poll; the ignored one was sent later but arrives first.
    sent = stamp()
    await harness.client.fire(
        DEVICE_STATUS, {"deviceSerial": LIVING, "date": stamp(1), "status": "rebooting"}
    )
    await harness.client.fire(
        DEVICE_STATUS, {"deviceSerial": LIVING, "date": sent, "status": "disconnected"}
    )
    assert coordinator.devices[LIVING]["connected"] is False


async def test_near_future_event_date_does_not_block_later_events(push, harness, coordinator):
    await start(push, harness)
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(200), "roomTemp": 22}
    )
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(1), "roomTemp": 23}
    )
    assert coordinator.devices[LIVING]["roomTemp"] == 23


async def test_handshake_that_never_answers_times_out(push, harness, monkeypatch):
    monkeypatch.setattr(push_module, "_HANDSHAKE_TIMEOUT", 0.01)
    harness.outcomes = ["hang"]
    push.start()
    for _ in range(200):
        if harness.delays:
            break
        await asyncio.sleep(0.01)
    assert harness.delays, "push stalled in a handshake that never answered"
    assert harness.clients[0].disconnected
    harness.ticks.release()
    await settle(lambda: push.connected)


async def test_stop_finishes_a_disconnect_the_cancelled_task_left(push, harness):
    await start(push, harness)
    client = harness.client
    harness.disconnect_gate = asyncio.Event()
    await client.drop()
    await settle(lambda: push._task is not None and not push.connected)
    await settle()  # _run is now waiting inside client.disconnect()
    stopping = asyncio.ensure_future(push.async_stop())
    await settle(lambda: push._task is None)
    harness.disconnect_gate.set()
    await stopping
    assert client.disconnected
    assert push._client is None


async def test_transport_closed_during_handshake_reconnects(push, harness):
    harness.outcomes = ["dropped"]
    push.start()
    await settle(lambda: harness.delays)
    assert not push.connected
    assert harness.clients[0].disconnected
    harness.ticks.release()
    await settle(lambda: len(harness.clients) == 2 and push.connected)


async def test_connect_while_disconnecting_is_ignored(push, harness):
    await start(push, harness)
    client = harness.client
    harness.disconnect_gate = asyncio.Event()
    await client.drop()
    await settle()  # _run is now waiting inside client.disconnect()
    await client.handlers["connect"]()  # late CONNECT from its read loop
    assert not push.connected
    assert not push._sync_tasks
    harness.disconnect_gate.set()


async def test_older_event_dropped_when_cloud_clock_is_slightly_ahead(
    push, harness, coordinator
):
    await start(push, harness)
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(3), "roomTemp": 22}
    )
    await harness.client.fire(
        "device_update", {"deviceSerial": LIVING, "date": stamp(2), "roomTemp": 23}
    )
    assert coordinator.devices[LIVING]["roomTemp"] == 22


async def test_overlapping_stops_disconnect_once(push, harness):
    """Unload and Home Assistant stop at the same moment share one stop."""
    await start(push, harness)
    client = harness.client
    harness.disconnect_gate = asyncio.Event()
    first = asyncio.ensure_future(push.async_stop())
    await settle(lambda: client.disconnects == 1)  # first stop is disconnecting
    second = asyncio.ensure_future(push.async_stop())
    await settle()
    assert client.disconnects == 1  # the second waits for the first
    assert not second.done()
    harness.disconnect_gate.set()
    await asyncio.gather(first, second)
    assert client.disconnects == 1
    assert client.disconnected


async def test_placeholder_read_does_not_confirm_with_a_pushed_value(
    push, harness, api, coordinator, fast_sleep
):
    await start(push, harness)
    await coordinator.async_send(LIVING, {"fanSpeed": "quiet"})
    assert coordinator.pending.get(LIVING)
    await update(harness, fanSpeed="quiet")  # shown by the display fill below
    api.details[LIVING]["fanSpeed"] = "unset"
    await poll(coordinator)
    assert coordinator.devices[LIVING]["fanSpeed"] == "quiet"
    assert coordinator.pending.get(LIVING)  # the read itself did not show it


async def test_read_does_not_clear_while_a_newer_held_value_differs(
    push, harness, api, coordinator, fast_sleep
):
    """The read shows the command, but a newer pushed record says otherwise:
    the command stays pending (shown) rather than exposing that value."""
    api.details[LIVING]["updatedAt"] = stamp(-120)
    await start(push, harness)
    await coordinator.async_send(LIVING, {"spCool": 24})
    assert coordinator.pending.get(LIVING)
    await update(harness, spCool=23.5, updatedAt=stamp())  # newer record
    api.details[LIVING].update(spCool=24, updatedAt=stamp(-60))  # older record
    await poll(coordinator)
    assert coordinator.devices[LIVING]["spCool"] == 23.5
    assert coordinator.pending.get(LIVING)
    assert coordinator.device_state(LIVING)["spCool"] == 24


async def test_connect_error_after_connect_counts_as_a_disconnect(push, harness):
    await start(push, harness)
    client = harness.client
    await client.handlers["connect_error"]({"message": "server error"})
    assert not push.connected
    await settle(lambda: harness.delays)
    harness.ticks.release()
    await settle(lambda: len(harness.clients) == 2 and push.connected)


async def test_disconnect_that_times_out_is_retried_to_close_the_session(
    push, harness, monkeypatch
):
    await start(push, harness)
    client = harness.client
    monkeypatch.setattr(push_module, "_DISCONNECT_TIMEOUT", 0.01)
    harness.disconnect_hangs_once = True
    await push.async_stop()
    assert client.disconnects == 2
    assert client.disconnected


async def test_handshake_that_drops_does_not_reset_the_refresh_limit(push, harness, api):
    """Refused, refreshed, then a connect that never completes, then refused
    again: the new token already had its one refresh."""
    harness.outcomes = ["jwt expired", "dropped", "jwt expired"]
    await start(push, harness)
    assert api.calls.count("refresh") == 1
    for n in (2, 3):
        harness.ticks.release()
        await settle(lambda n=n: len(harness.delays) == n)
    assert api.calls.count("refresh") == 1


async def test_cancelled_stop_caller_does_not_cancel_the_stop(push, harness):
    await start(push, harness)
    client = harness.client
    harness.disconnect_gate = asyncio.Event()
    first = asyncio.ensure_future(push.async_stop())
    await settle(lambda: client.disconnects == 1)
    second = asyncio.ensure_future(push.async_stop())
    await settle()
    first.cancel()  # e.g. unload gave up waiting
    await settle()
    harness.disconnect_gate.set()
    await second
    assert client.disconnects == 1
    assert client.disconnected
    assert push._client is None and not push._closing


async def test_diagnostics_count_connects_and_events(push, harness):
    assert push.diagnostics == {
        "connected": False,
        "subscribed_devices": 0,
        "connects": 0,
        "events": 0,
        "seconds_since_last_event": None,
    }
    await start(push, harness)
    await update(harness, roomTemp=22.0)
    diagnostics = push.diagnostics
    assert diagnostics["connected"] is True
    assert diagnostics["subscribed_devices"] == 1
    assert diagnostics["connects"] == 1
    assert diagnostics["events"] == 1
    assert diagnostics["seconds_since_last_event"] in (0, 1)
    assert LIVING not in str(diagnostics)

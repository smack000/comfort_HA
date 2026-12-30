"""Shared fixtures for the kumo_cloud tests.

The tests run against the real Home Assistant package (base classes,
exceptions, DataUpdateCoordinator) with a fake Kumo Cloud behind it. Nothing
here talks to the network.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import frame  # noqa: E402
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM  # noqa: E402

from custom_components.kumo_cloud import hold, settle  # noqa: E402
from custom_components.kumo_cloud.api import CommandSuperseded  # noqa: E402
from custom_components.kumo_cloud.coordinator import (  # noqa: E402
    KumoCloudDataUpdateCoordinator,
)

# Austin's three serials, as they appear in the Home Assistant log.
_REAL_SLEEP = asyncio.sleep

LIVING = "9999P0000000091F"
SECOND = "9999P0000000073F"
PRIMARY = "9999P0000000085F"

PROFILE = [
    {
        "numberOfFanSpeeds": 5,
        "hasVaneSwing": True,
        "hasVaneDir": True,
        "hasModeHeat": True,
        "hasModeDry": True,
        "hasModeVent": True,
        "hasModeAuto": True,
        "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 16},
        "maximumSetPoints": {"heat": 31, "cool": 31, "auto": 31},
    }
]


def zone(serial: str, name: str, zone_id: str | None = None) -> dict[str, Any]:
    return {
        "id": zone_id or f"zone-{serial[-4:]}",
        "name": name,
        "adapter": {"deviceSerial": serial, "hasSensor": False, "connected": True},
    }


def detail(**overrides: Any) -> dict[str, Any]:
    """A device record shaped like GET /v3/devices/{serial}."""
    record = {
        "roomTemp": 21.5,
        "spHeat": 20,
        "spCool": 23.5,
        "operationMode": "autoHeat",
        "power": 1,
        "fanSpeed": "auto",
        "airDirection": "vertical",
        "humidity": 45,
        "connected": True,
    }
    record.update(overrides)
    return record


class FakeAPI:
    """Scriptable stand-in for KumoCloudAPI."""

    def __init__(self) -> None:
        self.zones: list[dict[str, Any]] = [zone(LIVING, "Living and Kitchen")]
        self.details: dict[str, Any] = {LIVING: detail()}
        self.profile: Any = PROFILE
        self.status: Any = {"firmwareVersion": "02.08.08", "routerRssi": -40}
        self.notifications: Any = None
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.send_results: list[Any] = []  # exceptions to raise, in order
        self.zones_errors: list[Exception] = []
        self.refresh_error: Exception | None = None
        self.login_error: Exception | None = None
        self.calls: list[str] = []
        self.send_gate: asyncio.Event | None = None
        # Held after the request is recorded (the cloud has it) and before the
        # answer comes back.
        self.response_gate: asyncio.Event | None = None
        self.detail_gates: list[asyncio.Event] = []
        self.held_gates: list[asyncio.Event] = []  # detail gates a read waits on
        self.detail_requests = 0
        self.username: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self._refresh_lock = asyncio.Lock()
        self.token_expires_at = None
        self.token_generation = 1
        self._on_token_update: Any = None
        self.next_tokens: tuple[str, str] | None = None
        self.token_needs_refresh = False
        self.access_token_error: Exception | None = None
        self.clock_offset: float | None = 0.0

    def _rotate(self) -> None:
        """Like KumoCloudAPI._store_tokens: a new generation, saved if scripted."""
        self.token_generation += 1
        if self.next_tokens is not None:
            self.access_token, self.refresh_token = self.next_tokens
            if self._on_token_update is not None:
                self._on_token_update()

    async def async_get_access_token(self) -> str:
        self.calls.append("get_access_token")
        if self.access_token_error is not None:
            raise self.access_token_error
        return self.access_token or ""

    def _token_needs_refresh(self) -> bool:
        return self.token_needs_refresh

    async def get_account_info(self) -> dict[str, Any]:
        self.calls.append("get_account_info")
        return {}

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        self.calls.append("get_zones")
        if self.zones_errors:
            raise self.zones_errors.pop(0)
        return self.zones

    async def get_device_details(
        self, serial: str, *, once: bool = False, timeout: float = 30
    ) -> dict[str, Any]:
        # The record is read when the request goes out; a gate (one per
        # request, in order) holds its answer back, like a slow response.
        value = self.details[serial]
        self.detail_requests += 1
        if self.detail_gates:
            gate = self.detail_gates.pop(0)
            self.held_gates.append(gate)
            await gate.wait()
        if isinstance(value, Exception):
            raise value
        return dict(value)

    async def get_device_profile(self, serial: str) -> Any:
        if isinstance(self.profile, Exception):
            raise self.profile
        return self.profile

    async def get_device_status(self, serial: str) -> Any:
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    async def get_zone_notification_preferences(self, zone_id: str) -> Any:
        return self.notifications

    async def get_wireless_sensor(self, serial: str) -> Any:
        return None

    async def refresh_access_token(self) -> None:
        self.calls.append("refresh")
        if self.refresh_error:
            raise self.refresh_error
        self._rotate()

    async def login(self, username: str, password: str) -> dict[str, Any]:
        self.calls.append(f"login:{username}")
        if self.login_error:
            raise self.login_error
        self._rotate()
        return {}

    async def send_command(
        self, serial: str, commands: dict[str, Any], still_wanted: Any
    ) -> dict[str, Any]:
        await _REAL_SLEEP(0)  # a real request always yields to the loop
        if self.send_gate is not None:
            await self.send_gate.wait()
        # Required, as in KumoCloudAPI: asked right before the POST.
        if not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        self.sent.append((serial, dict(commands)))
        if self.response_gate is not None:
            await self.response_gate.wait()
        if self.send_results:
            result = self.send_results.pop(0)
            if isinstance(result, Exception):
                raise result
        return {"devices": [serial]}


@pytest_asyncio.fixture
async def lite_hass(tmp_path):
    """A bare HomeAssistant object: enough for entities and the coordinator.

    Named lite_hass so it does not hide the full `hass` fixture of
    pytest-homeassistant-custom-component, which test_integration.py uses.
    """
    instance = HomeAssistant(str(tmp_path))
    instance.config.units = US_CUSTOMARY_SYSTEM
    frame.async_setup(instance)
    yield instance
    await instance.async_stop(force=True)


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest_asyncio.fixture
async def coordinator(lite_hass, api):
    coordinator = KumoCloudDataUpdateCoordinator(
        lite_hass, api, "site-1", config_entry=None
    )
    yield coordinator
    # Release what a failed test left held, so no request's task hangs on it.
    for gate in (api.send_gate, api.response_gate, *api.detail_gates, *api.held_gates):
        if gate is not None:
            gate.set()
    # Cancel the pending-command windows so no timer outlives the test.
    await coordinator.async_shutdown()


@pytest.fixture
def no_hold(monkeypatch):
    """Setpoints never wait for the ones before them (hold.py): for the tests of
    the send queue and the settle check themselves. test_hold.py has the hold's."""
    monkeypatch.setattr(hold, "CAP", 0.0)
    monkeypatch.setattr(hold, "CAP_OFF", 0.0)


@pytest.fixture
def no_cover(monkeypatch):
    """The settle check does not keep a sent command shown: for the tests of a
    pending command's window alone. They cut it to a fraction of a second, while
    the check that would keep the command shown still takes 180 s."""
    monkeypatch.setattr(settle.UnitCheck, "cover", lambda *args: None)
    monkeypatch.setattr(hold, "STALE_FOR", 0.0)


@pytest.fixture
def fast_sleep(monkeypatch):
    """Make asyncio.sleep return at once, recording the requested delays."""
    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def _sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return delays

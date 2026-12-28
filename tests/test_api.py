"""KumoCloudAPI: error classification and token refresh."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest.mock import MagicMock

import json

import aiohttp
import pytest

from custom_components.kumo_cloud import api as api_module
from custom_components.kumo_cloud.api import (
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
)


class FakeResponse:
    def __init__(
        self, status: int = 200, payload: Any = None, date: str | None = None
    ) -> None:
        self.status = status
        self.headers = {} if date is None else {"Date": date}
        self._payload = payload if payload is not None else {}
        self.content_type = "application/json"

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(MagicMock(), (), status=self.status)

    async def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FakeSession:
    """Answers from a queue; an exception in the queue is raised on connect."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[tuple[str, str, Any]] = []

    def _next(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append((method, url, kwargs.get("json")))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._next("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._next("POST", url, **kwargs)


def make_api(monkeypatch, session: FakeSession, on_token_update=None) -> KumoCloudAPI:
    monkeypatch.setattr(api_module, "async_get_clientsession", lambda hass: session)
    client = KumoCloudAPI(MagicMock(), on_token_update=on_token_update)
    client.access_token = "access"
    client.refresh_token = "refresh-0"
    return client


def dns_error() -> aiohttp.ClientConnectorError:
    """The error in Austin's log: 'Timeout while contacting DNS servers'."""
    return aiohttp.ClientConnectorDNSError(
        MagicMock(host="app-prod.kumocloud.com", port=443, ssl=True),
        OSError("Timeout while contacting DNS servers"),
    )


async def test_login_wrong_password_is_an_auth_error(monkeypatch):
    """A 403 on /login must surface as KumoCloudAuthError.

    Before the fix the catch-all `except Exception` re-wrapped it as
    KumoCloudConnectionError, so the config flow answered "cannot connect"
    and setup raised ConfigEntryNotReady (retry forever) instead of
    ConfigEntryAuthFailed (ask for the password).
    """
    client = make_api(monkeypatch, FakeSession(FakeResponse(403)))
    with pytest.raises(KumoCloudAuthError):
        await client.login("user@example.com", "wrong")


async def test_login_server_error_is_a_connection_error(monkeypatch):
    client = make_api(monkeypatch, FakeSession(FakeResponse(503)))
    with pytest.raises(KumoCloudConnectionError):
        await client.login("user@example.com", "pw")


async def test_login_stores_tokens(monkeypatch):
    payload = {"token": {"access": "a1", "refresh": "r1"}}
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)))
    await client.login("user@example.com", "pw")
    assert (client.access_token, client.refresh_token) == ("a1", "r1")


async def test_request_dns_failure_is_a_connection_error(monkeypatch):
    """Replays Austin 2026-11-27 03:07, 11-30 04:28 (DNS timeout on a GET).

    aiohttp's connector error used to leave _request unclassified and reach
    the coordinator's catch-all as "Unexpected error".
    """
    client = make_api(monkeypatch, FakeSession(dns_error()))
    with pytest.raises(KumoCloudConnectionError, match="Connection error"):
        await client.get_zones("site-1")


async def test_refresh_dns_failure_is_a_connection_error(monkeypatch):
    """Replays Austin 2026-12-01 15:06 (DNS timeout inside the token refresh)."""
    client = make_api(monkeypatch, FakeSession(dns_error()))
    client.token_expires_at = datetime.now() - timedelta(seconds=1)
    with pytest.raises(KumoCloudConnectionError, match="during refresh"):
        await client.get_zones("site-1")


async def test_request_401_is_an_auth_error(monkeypatch):
    client = make_api(monkeypatch, FakeSession(FakeResponse(401)))
    with pytest.raises(KumoCloudAuthError):
        await client.get_zones("site-1")


async def test_parallel_requests_refresh_the_token_once(monkeypatch):
    """The coordinator sends 4-5 requests at once per device.

    With an expired token each of them used to start its own refresh with the
    same refresh token.
    """

    class SlowRefreshSession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.refreshes = 0

        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            self.refreshes += 1
            return SlowResponse(200, {"access": "a2", "refresh": "r2"})

        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse(200, {"ok": True})

    class SlowResponse(FakeResponse):
        async def json(self) -> Any:
            await asyncio.sleep(0.01)
            return self._payload

    session = SlowRefreshSession()
    client = make_api(monkeypatch, session)
    client.token_expires_at = datetime.now() - timedelta(seconds=1)

    await asyncio.gather(*(client.get_device_details("S") for _ in range(5)))

    assert session.refreshes == 1
    assert client.refresh_token == "r2"


# --- saving rotated tokens ----------------------------------------------------


async def test_login_stores_tokens_and_calls_callback(monkeypatch):
    saved = MagicMock()
    payload = {"token": {"access": "a1", "refresh": "r1"}}
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)), saved)
    await client.login("user@example.com", "pw")
    assert (client.access_token, client.refresh_token) == ("a1", "r1")
    assert client.token_generation == 1
    saved.assert_called_once_with()


async def test_refresh_stores_new_pair_and_calls_callback(monkeypatch):
    saved = MagicMock()
    payload = {"access": "a2", "refresh": "r2"}
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)), saved)
    before = client.token_generation
    await client.refresh_access_token()
    assert (client.access_token, client.refresh_token) == ("a2", "r2")
    assert client.token_generation == before + 1
    saved.assert_called_once_with()


@pytest.mark.parametrize(
    "payload",
    [
        {"access": "a2"},
        {"refresh": "r2"},
        {"access": "", "refresh": "r2"},
        {"access": "a2", "refresh": None},
        {"access": 5, "refresh": "r2"},
        ["a2", "r2"],
    ],
)
async def test_invalid_token_pair_keeps_old_tokens(monkeypatch, payload):
    saved = MagicMock()
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)), saved)
    with pytest.raises(KumoCloudConnectionError, match="invalid token pair"):
        await client.refresh_access_token()
    assert (client.access_token, client.refresh_token) == ("access", "refresh-0")
    assert client.token_generation == 0
    saved.assert_not_called()


@pytest.mark.parametrize(
    "payload", [{}, {"token": None}, {"token": {"access": "a1"}}, {"token": {"access": "a1", "refresh": ""}}]
)
async def test_invalid_login_answer_keeps_old_tokens(monkeypatch, payload):
    saved = MagicMock()
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)), saved)
    with pytest.raises(KumoCloudConnectionError):
        await client.login("user@example.com", "pw")
    assert (client.access_token, client.refresh_token) == ("access", "refresh-0")
    assert client.token_generation == 0
    saved.assert_not_called()


async def test_failing_token_save_does_not_fail_the_login(monkeypatch, caplog):
    saved = MagicMock(side_effect=RuntimeError("entry gone"))
    payload = {"token": {"access": "a1", "refresh": "r1"}}
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)), saved)
    await client.login("user@example.com", "pw")
    assert client.access_token == "a1"
    assert "Could not save the new Kumo Cloud tokens" in caplog.text


async def test_get_access_token_refreshes_near_expiry(monkeypatch):
    payload = {"access": "a2", "refresh": "r2"}
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, payload)))
    client.token_expires_at = datetime.now() - timedelta(seconds=1)
    assert await client.async_get_access_token() == "a2"
    assert client.token_generation == 1


async def test_get_access_token_without_token_is_an_auth_error(monkeypatch):
    client = make_api(monkeypatch, FakeSession())
    client.access_token = None
    with pytest.raises(KumoCloudAuthError):
        await client.async_get_access_token()


def not_json() -> json.JSONDecodeError:
    """What aiohttp raises for a JSON content type with a body that is not JSON."""
    return json.JSONDecodeError("Expecting value", "<html>", 0)


async def test_refresh_with_invalid_json_is_a_connection_error(monkeypatch):
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, not_json())))
    with pytest.raises(KumoCloudConnectionError):
        await client.refresh_access_token()
    assert client.refresh_token == "refresh-0"


async def test_request_with_invalid_json_is_a_connection_error(monkeypatch):
    client = make_api(monkeypatch, FakeSession(FakeResponse(200, not_json())))
    client.token_expires_at = None
    monkeypatch.setattr(client, "_token_needs_refresh", lambda: False)
    with pytest.raises(KumoCloudConnectionError):
        await client.get_sites()


# ---- the cloud's clock, and a read tried once (hold.py) ----------------------


async def test_the_clock_offset_is_the_median_of_the_date_headers(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(api_module.time, "time", lambda: now)

    def dated(offset: float) -> FakeResponse:
        return FakeResponse(date=format_datetime(datetime.fromtimestamp(now + offset, UTC)))

    session = FakeSession(
        dated(7), dated(8), FakeResponse(), FakeResponse(date="nonsense"), dated(8)
    )
    client = make_api(monkeypatch, session)
    for _ in range(4):
        await client.get_device_details("x")
        assert client.clock_offset is None  # two samples at most so far
    await client.get_device_details("x")
    assert client.clock_offset == 8.5  # 7.5, 8.5, 8.5


async def test_a_clock_that_was_set_empties_the_samples(monkeypatch):
    """Ours went back 10 s: with the old offset an echo would look late."""
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(api_module.time, "time", lambda: clock["now"])
    date = format_datetime(datetime.fromtimestamp(clock["now"], UTC))
    client = make_api(monkeypatch, FakeSession(*(FakeResponse(date=date) for _ in range(6))))
    for _ in range(3):
        await client.get_device_details("x")
    assert client.clock_offset == 0.5
    clock["now"] -= 10
    await client.get_device_details("x")
    assert client.clock_offset is None
    for _ in range(2):
        await client.get_device_details("x")
    assert client.clock_offset == 10.5


async def test_an_error_answer_still_carries_the_clock(monkeypatch):
    date = format_datetime(datetime.now(UTC))
    session = FakeSession(*(FakeResponse(429, date=date) for _ in range(3)))
    client = make_api(monkeypatch, session)
    for _ in range(3):
        with pytest.raises(KumoCloudConnectionError):
            await client.get_device_details("x", once=True)
    assert abs(client.clock_offset) < 3


@pytest.mark.parametrize("answer", [FakeResponse(429), asyncio.TimeoutError()])
async def test_a_read_tried_once_does_not_back_off(monkeypatch, fast_sleep, answer):
    session = FakeSession(answer)
    client = make_api(monkeypatch, session)
    with pytest.raises(KumoCloudConnectionError):
        await client.get_device_details("x", once=True, timeout=5)
    assert len(session.requests) == 1
    assert fast_sleep == []


async def test_no_retry_of_a_timed_out_read_after_shutdown(monkeypatch):
    session = FakeSession(asyncio.TimeoutError(), FakeResponse())
    client = make_api(monkeypatch, session)

    async def shut_down(delay: float) -> None:
        client.closed = True

    monkeypatch.setattr(api_module.asyncio, "sleep", shut_down)
    with pytest.raises(KumoCloudConnectionError, match="Shut down"):
        await client.get_device_details("x")
    assert len(session.requests) == 1


async def test_a_command_no_longer_wanted_after_a_wait_is_not_sent_again(
    monkeypatch, fast_sleep
):
    """A 429 waits a minute before the second try: what was wanted can change."""
    session = FakeSession(FakeResponse(429), FakeResponse(200, {}))
    client = make_api(monkeypatch, session)
    answers = iter([True, False])

    async def wanted() -> bool:
        return next(answers)

    with pytest.raises(api_module.CommandSuperseded):
        await client.send_command("S", {"operationMode": "auto"}, wanted)
    assert len(session.requests) == 1

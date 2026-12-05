"""HTTP errors stay distinct."""

import asyncio

import aiohttp
import pytest
from custom_components.moonlight.client import MoonLightClient
from custom_components.moonlight.const import CONNECT_TIMEOUT, REQUEST_TIMEOUT
from custom_components.moonlight.exceptions import MoonLightCommandError, MoonLightConnectionError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import HOST, PORT, silent_port

# Captured before the autouse fixture replaces the method with the fake socket.
_REAL_WS_CONNECT = MoonLightClient.ws_connect


async def test_refused_control_uses_the_device_reason(hass, aioclient_mock) -> None:
    """POST /api/control's error string is the exception message."""
    aioclient_mock.post(
        f"http://{HOST}:{PORT}/api/control",
        status=400,
        json={"error": "value out of range"},
    )
    client = MoonLightClient(async_get_clientsession(hass), HOST, PORT)
    with pytest.raises(MoonLightCommandError, match="value out of range"):
        await client.async_set_control("Pulse", "speed", 999)


async def test_https_address_is_requested_with_tls(hass, aioclient_mock) -> None:
    """An https device is read at https://, not at http:// on the same port."""
    aioclient_mock.get(f"https://{HOST}:{PORT}/api/system", json={"name": "MM"})
    client = MoonLightClient(async_get_clientsession(hass), HOST, PORT, tls=True)
    assert await client.async_get_system() == {"name": "MM"}


async def test_a_request_bounds_tcp_connect(hass, monkeypatch) -> None:
    """The call allows 3 seconds to connect and 10 seconds altogether."""
    session = async_get_clientsession(hass)
    seen: dict[str, aiohttp.ClientTimeout] = {}

    class _Refused:
        async def __aenter__(self) -> None:
            raise aiohttp.ClientConnectionError("refused")

        async def __aexit__(self, *_exc: object) -> None:
            return None

    def _request(method: str, url: str, **kwargs: object) -> _Refused:
        timeout = kwargs["timeout"]
        assert isinstance(timeout, aiohttp.ClientTimeout)
        seen["timeout"] = timeout
        return _Refused()

    monkeypatch.setattr(session, "request", _request)
    client = MoonLightClient(session, HOST, PORT)
    with pytest.raises(MoonLightConnectionError, match="unreachable"):
        await client.async_get_system()
    assert seen["timeout"].total == REQUEST_TIMEOUT
    assert seen["timeout"].sock_connect == CONNECT_TIMEOUT


async def test_the_socket_open_stops_while_the_host_is_silent(hass, monkeypatch, socket_enabled) -> None:
    """Opening `/ws` returns while the handshake is still outstanding."""
    monkeypatch.setattr("custom_components.moonlight.client.REQUEST_TIMEOUT", 0.2)
    session = async_get_clientsession(hass)
    with silent_port() as port:
        client = MoonLightClient(session, "127.0.0.1", port)
        with pytest.raises(MoonLightConnectionError, match="did not open within 0.2 seconds"):
            await asyncio.wait_for(_REAL_WS_CONNECT(client, heartbeat=None), timeout=2)


async def test_system_without_a_mac_is_still_json(hass, aioclient_mock) -> None:
    """v6 `/api/system` has no MAC. The client returns the body and the tree supplies the MAC."""
    aioclient_mock.get(f"http://{HOST}:{PORT}/api/system", json={"fps": 40})
    client = MoonLightClient(async_get_clientsession(hass), HOST, PORT)
    assert await client.async_get_system() == {"fps": 40}

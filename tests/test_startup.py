"""The first read matches WLED: one attempt, other tasks run, Home Assistant retries later.

A dropped socket, after the entry has loaded, sleeps and tries again. That loop does not
run while the first read is failing.
"""

import asyncio
import time

import pytest
from custom_components.moonlight import coordinator as coordinator_mod
from custom_components.moonlight.client import MoonLightClient
from custom_components.moonlight.const import DOMAIN
from custom_components.moonlight.diagnostics import async_get_config_entry_diagnostics
from custom_components.moonlight.exceptions import (
    MoonLightConnectionError,
    MoonLightResponseError,
)
from custom_components.moonlight.system_health import system_health_info
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import HOST, MAC, PORT, mock_device, settle_entry
from .test_init import _setup


def _entry(hass, unique: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: HOST, CONF_PORT: PORT},
        unique_id=unique,
        title=unique,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    "failure",
    [MoonLightConnectionError("refused"), MoonLightResponseError("not json"), RuntimeError("boom")],
)
async def test_any_read_failure_is_one_attempt(hass, monkeypatch, failure) -> None:
    """A connection error, a bad body, and an unexpected error do not try again at once."""
    calls = 0

    async def fail(self) -> None:
        nonlocal calls
        calls += 1
        raise failure

    monkeypatch.setattr(MoonLightClient, "async_get_system", fail)
    entry = _entry(hass, MAC)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.3)
    assert calls == 1
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_the_socket_retry_doubles_after_the_entry_has_loaded(hass, aioclient_mock, monkeypatch) -> None:
    """The tree is loaded. A socket that fails waits, and the wait doubles."""
    monkeypatch.setattr(coordinator_mod, "RETRY_MIN_SECONDS", 0.05)
    monkeypatch.setattr(coordinator_mod, "RETRY_MAX_SECONDS", 0.2)
    times: list[float] = []

    async def fail_socket(self, *, heartbeat: float | None = None) -> None:
        times.append(time.monotonic())
        raise MoonLightConnectionError("socket down")

    mock_device(aioclient_mock)
    monkeypatch.setattr(MoonLightClient, "ws_connect", fail_socket)
    entry = _entry(hass, MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.45)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.ready is True
    assert hass.states.get("light.mm_abcd_control_light").state == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)
    assert len(times) >= 3
    assert times[1] - times[0] >= 0.04
    assert times[2] - times[1] >= 0.08


async def test_a_second_setup_publishes_the_tree(hass, aioclient_mock, monkeypatch) -> None:
    """The first attempt fails. The next setup, which is Home Assistant's retry, loads the light."""
    original = MoonLightClient.async_get_system
    calls = 0

    async def flaky(self):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise MoonLightConnectionError("refused")
        return await original(self)

    monkeypatch.setattr(MoonLightClient, "async_get_system", flaky)
    mock_device(aioclient_mock)
    entry = _entry(hass, MAC)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    # The timer Home Assistant scheduled is the same call it makes after the wait.
    entry.async_cancel_retry_setup()
    await entry.async_setup_locked(hass)
    await settle_entry(hass, entry)
    assert calls >= 2
    assert hass.states.get("light.mm_abcd_control_light").state == "on"


async def test_a_down_host_leaves_the_entry_unloaded(hass, aioclient_mock, monkeypatch) -> None:
    """Diagnostics and a command see an entry that is waiting to retry, and the command returns at once."""
    entry = await _setup(hass, aioclient_mock)
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    assert device is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    async def refuse(self) -> None:
        raise MoonLightConnectionError("refused")

    monkeypatch.setattr(MoonLightClient, "async_get_system", refuse)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    health = await system_health_info(hass)
    assert health[entry.title] == "not loaded"
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["connected"] is False
    assert report["modules"] == []
    with pytest.raises(ServiceValidationError):
        await asyncio.wait_for(
            hass.services.async_call(
                DOMAIN,
                "set_control",
                {"device_id": device.id, "module": "Pulse", "control": "speed", "value": "40"},
                blocking=True,
            ),
            timeout=1,
        )

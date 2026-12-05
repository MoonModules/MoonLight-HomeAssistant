"""Lite mode as the entry lives it: a reload, a retry, a repeat connection and a failed read."""

from __future__ import annotations

import logging

from custom_components.moonlight.const import DOMAIN
from custom_components.moonlight.models import is_lite
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .conftest import HOST, MAC, PORT, settle_entry, state, system
from .test_init import PIPELINE, _setup

BOARD = {"freeInternal": 95192, "freeHeap": 95192}


def _board() -> dict:
    body = system()
    body.update(BOARD)
    return body


def _extra_root() -> dict:
    return {
        "name": "Extra",
        "type": "Extra",
        "role": "generic",
        "enabled": True,
        "respectsEnabled": False,
        "controls": [],
    }


def test_an_unknown_lite_value_is_off() -> None:
    """Only On and Auto turn Lite mode on. A stored value the form no longer offers does not."""
    assert is_lite({"lite_mode": "banana"}, BOARD) is False
    assert is_lite({"lite_mode": True}, BOARD) is False


async def test_a_reload_into_lite_removes_the_system_page(hass, aioclient_mock) -> None:
    """An entry that showed System on a board loses that device and its entities when Lite mode applies."""
    entry = await _setup(hass, aioclient_mock, system_body=_board(), options={**PIPELINE, "lite_mode": "off"})
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    assert devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_System"), entry.entry_id) is not None
    system_rows = [
        row for row in er.async_entries_for_config_entry(entities, entry.entry_id) if "_System_" in row.unique_id
    ]
    assert system_rows

    hass.config_entries.async_update_entry(entry, options={**PIPELINE, "lite_mode": "on"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_System"), entry.entry_id) is None
    assert not [
        row for row in er.async_entries_for_config_entry(entities, entry.entry_id) if "_System_" in row.unique_id
    ]
    assert devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Layouts"), entry.entry_id) is not None


async def test_a_lite_selection_past_eight_names_warns_once(hass, aioclient_mock, moonlight_ws, caplog) -> None:
    """The warning names the cut once per entry, not once per connection."""
    body = state()
    body["modules"].append(_extra_root())
    options = {
        "lite_mode": "on",
        "show_layouts": True,
        "show_effects": True,
        "show_drivers": True,
        "show_files": True,
        "show_network": True,
        "show_services": True,
        "show_firmware": True,
        "show_other": True,
    }
    caplog.set_level(logging.WARNING, logger="custom_components.moonlight")
    entry = await _setup(hass, aioclient_mock, state_body=body, options=options)
    coordinator = entry.runtime_data
    sent = [frame for frame in moonlight_ws.sent if "subscribe" in frame]
    assert len(sent[-1]["subscribe"]) == 8
    assert "Extra" not in sent[-1]["subscribe"]
    for _ in range(2):
        coordinator._subscription_sent = None
        await coordinator._async_send_subscription(coordinator._ws)
    warned = [r for r in caplog.records if "Lite mode and the options name" in r.getMessage()]
    assert len(warned) == 1


async def test_a_failed_catalog_read_does_not_hold_setup_and_is_tried_again(hass, aioclient_mock) -> None:
    """A device that fails GET /api/types sets up with no effect types. The next connection reads it again."""
    from .conftest import mock_device

    mock_device(aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"http://{HOST}:{PORT}/api/system", json=system())
    aioclient_mock.get(f"http://{HOST}:{PORT}/api/state", json=state())
    aioclient_mock.get(f"http://{HOST}:{PORT}/api/types", status=500)
    entry = await _setup_without_stubs(hass)
    coordinator = entry.runtime_data
    assert coordinator.connected is True
    assert coordinator.catalog == ()
    assert coordinator._catalog_loaded is False

    aioclient_mock.clear_requests()
    mock_device(aioclient_mock)
    coordinator._async_start_catalog()
    await hass.async_block_till_done()
    assert coordinator._catalog_loaded is True
    assert coordinator.catalog


async def test_the_catalog_read_starts_once_at_a_time(hass, aioclient_mock) -> None:
    """A second request while the first runs adds no task."""
    entry = await _setup(hass, aioclient_mock)
    coordinator = entry.runtime_data
    coordinator._catalog_loaded = False
    coordinator._catalog_task = None
    coordinator._async_start_catalog()
    first = coordinator._catalog_task
    coordinator._async_start_catalog()
    assert coordinator._catalog_task is first
    await hass.async_block_till_done()


async def _setup_without_stubs(hass):
    """Setup with the stubs the caller already registered."""
    from homeassistant.const import CONF_HOST, CONF_PORT
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: HOST, CONF_PORT: PORT}, unique_id=MAC)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle_entry(hass, entry)
    return entry

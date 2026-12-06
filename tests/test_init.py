"""Setup, the socket, and the side-nav devices."""

import asyncio
import hashlib
import json
import time
from pathlib import Path
from types import MappingProxyType

import aiohttp
from aiohttp import WSMsgType
from aiohttp.http_websocket import WSMessage
from custom_components.moonlight import _async_register_cards
from custom_components.moonlight.client import MoonLightClient
from custom_components.moonlight.const import CONNECT_TIMEOUT, DOMAIN, HEARTBEAT_SECONDS
from custom_components.moonlight.coordinator import (
    _device_identifiers,
    _device_is_child,
    _device_kwargs,
)
from custom_components.moonlight.exceptions import MoonLightConnectionError
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL, UrlManager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import HOST, MAC, PORT, mock_device, settle_entry, silent_port, state, system

# One offline device holds TCP for CONNECT_TIMEOUT seconds, then raises ConfigEntryNotReady.
# Four devices are set up together, so the wait is one connect, not four.
_ATTEMPT_LIMIT = CONNECT_TIMEOUT + 2

# The pages past Control. Tests that read those devices pass this as options.
PIPELINE = {
    "show_layouts": True,
    "show_effects": True,
    "show_drivers": True,
    "show_system": True,
}


def _entity_id(hass, platform: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


async def _setup(hass, aioclient_mock, system_body=None, state_body=None, options=None, title="Mock Title"):
    mock_device(aioclient_mock, system_body=system_body, state_body=state_body)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: HOST, CONF_PORT: PORT},
        options=options or {},
        unique_id=MAC,
        title=title,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle_entry(hass, entry)
    return entry


async def test_setup_subscribes_and_orders_devices_like_the_nav(hass, aioclient_mock, moonlight_ws) -> None:
    """The socket subscribes to Control, and to Drivers alone so the light can read the palette."""
    entry = await _setup(hass, aioclient_mock)
    assert {"subscribe": ["Control"], "only": ["Drivers"]} in moonlight_ws.sent
    assert moonlight_ws.heartbeat == HEARTBEAT_SECONDS
    assert entry.runtime_data.connected is True
    registry = dr.async_get(hass)
    endpoint = registry.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    assert endpoint is not None
    assert endpoint.name == "MM-abcd"
    control = registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Control"), entry.entry_id)
    assert control is not None
    assert control.parent_device_id == endpoint.id
    assert control.name == "MM-abcd Control"
    for root in ("Layouts", "Effects", "Drivers", "System"):
        assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_{root}"), entry.entry_id) is None
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Pulse"), entry.entry_id) is None


def _named_pages(*names: str) -> dict:
    """A socket document that contains only those side-nav roots."""
    return {"modules": [module for module in state()["modules"] if module["name"] in names]}


async def test_a_control_document_keeps_effects_for_when_that_page_is_turned_on(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """A Control-only install still has Effects after the socket document, so the option can show it."""
    entry = await _setup(hass, aioclient_mock)
    assert "Effects" in entry.runtime_data.data.modules
    registry = dr.async_get(hass)
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Effects"), entry.entry_id) is None
    moonlight_ws.feed(_named_pages("Control", "Drivers"))
    await hass.async_block_till_done()
    assert "Effects" in entry.runtime_data.data.modules
    assert "Layer" in entry.runtime_data.data.modules
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Effects"), entry.entry_id) is None
    # The options flow reloads the entry. The socket subscribes again with the option on.
    object.__setattr__(entry, "options", MappingProxyType({"show_effects": True}))
    entry.runtime_data.async_sync_devices()
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Effects"), entry.entry_id) is not None
    await entry.runtime_data._async_send_subscription(entry.runtime_data._ws)
    moonlight_ws.feed(_named_pages("Control", "Drivers"))
    await hass.async_block_till_done()
    assert "Effects" not in entry.runtime_data.data.modules
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Effects"), entry.entry_id) is None


async def test_card_script_stays_cached_at_its_file_hash(hass, aioclient_mock) -> None:
    """The extra module URL is the file hash, so an unchanged card is the same cached address."""
    await _setup(hass, aioclient_mock)
    assert await async_setup_component(hass, "http", {})
    hass.data[DATA_EXTRA_MODULE_URL] = UrlManager(lambda *_args: None, [])
    assert await _async_register_cards(hass)
    path = Path(__file__).parents[1] / "custom_components" / "moonlight" / "www" / "moonlight-cards.js"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    assert f"/moonlight/moonlight-cards.js?v={digest}" in hass.data[DATA_EXTRA_MODULE_URL].urls


async def test_a_page_appears_when_its_option_is_on(hass, aioclient_mock) -> None:
    """Layouts, Effects, Drivers and System stay hidden until their options are on."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = dr.async_get(hass)
    endpoint = registry.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    for root in ("Control", "Layouts", "Effects", "Drivers", "System"):
        device = registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_{root}"), entry.entry_id)
        assert device is not None
        assert device.parent_device_id == endpoint.id


async def test_a_board_is_lite_and_subscribes_without_the_large_lists(hass, aioclient_mock, moonlight_ws) -> None:
    """A device that reports internal RAM leaves System out of the frame and out of its devices."""
    board = system()
    board["freeInternal"] = 95192
    entry = await _setup(hass, aioclient_mock, system_body=board, options=PIPELINE)
    assert entry.runtime_data.lite is True
    assert {"subscribe": ["Control", "Drivers", "Layouts", "Effects"]} in moonlight_ws.sent
    registry = dr.async_get(hass)
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_System"), entry.entry_id) is None
    assert registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Layouts"), entry.entry_id) is not None


async def test_lite_off_gives_a_board_the_system_page(hass, aioclient_mock, moonlight_ws) -> None:
    """The option overrides what the device reports."""
    board = system()
    board["freeInternal"] = 95192
    entry = await _setup(hass, aioclient_mock, system_body=board, options={**PIPELINE, "lite_mode": "off"})
    assert entry.runtime_data.lite is False
    assert {"subscribe": ["Control", "Drivers", "Layouts", "Effects", "System"]} in moonlight_ws.sent


async def test_a_computer_asks_for_the_whole_tree_past_eight_names(hass, aioclient_mock, moonlight_ws) -> None:
    """A device that reports no internal RAM is sent `*` when the pages need more than eight names."""
    options = {
        key: True
        for key in (
            "show_layouts",
            "show_effects",
            "show_drivers",
            "show_system",
            "show_files",
            "show_network",
            "show_devices",
            "show_services",
            "show_firmware",
        )
    }
    entry = await _setup(hass, aioclient_mock, options=options)
    assert entry.runtime_data.lite is False
    assert {"subscribe": ["*"]} in moonlight_ws.sent


async def test_the_catalog_loads_beside_the_socket(hass, aioclient_mock, moonlight_ws) -> None:
    """Setup does not wait for GET /api/types, and the catalog is there once the read has answered."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    assert entry.runtime_data.connected is True
    assert entry.runtime_data.catalog


async def test_older_firmware_keeps_commands_on_http(hass, aioclient_mock, moonlight_ws) -> None:
    """A version below 7.0.0 subscribes, and a control is still an HTTP post."""
    older = system()
    older["version"] = "6.0.0"
    entry = await _setup(hass, aioclient_mock, system_body=older, options=PIPELINE)
    assert {
        "subscribe": ["Control", "Drivers", "Layouts", "Effects", "System"]
    } in moonlight_ws.sent
    assert moonlight_ws.heartbeat is None
    assert entry.runtime_data._commands_on_socket is False
    aioclient_mock.post(f"http://{HOST}:{PORT}/api/control", json={"ok": True})
    device = dr.async_get(hass).async_get_child_device_by_identifier(
        (DOMAIN, f"{MAC}_Effects"), entry.entry_id
    )
    assert device is not None
    await hass.services.async_call(
        DOMAIN,
        "set_control",
        {"device_id": device.id, "module": "Pulse", "control": "speed", "value": "40"},
        blocking=True,
    )
    assert {"module": "Pulse", "control": "speed", "value": 40} not in moonlight_ws.sent
    posted = [
        call[2]
        for call in aioclient_mock.mock_calls
        if str(call[0]).lower() == "post" and str(call[1]).endswith("/api/control")
    ]
    assert {"module": "Pulse", "control": "speed", "value": 40} in posted


async def test_a_silent_host_yields_and_retries_later(hass, socket_enabled) -> None:
    """One offline host fails the connect, and another task runs during that wait.

    The listen queue on `silent_port` drops the handshake. Setup ends in `SETUP_RETRY`
    after the connect limit. A task scheduled beside it has to finish first, which fails
    if the connect busy-loops.
    """
    progressed = asyncio.Event()

    async def other() -> None:
        await asyncio.sleep(0.05)
        progressed.set()

    hass.async_create_task(other())
    with silent_port() as port:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_HOST: "127.0.0.1", CONF_PORT: port},
            unique_id=MAC,
        )
        entry.add_to_hass(hass)
        started = time.monotonic()
        ready = await asyncio.wait_for(
            hass.config_entries.async_setup(entry.entry_id),
            timeout=_ATTEMPT_LIMIT,
        )
        elapsed = time.monotonic() - started
    assert progressed.is_set()
    assert ready is False
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert elapsed >= CONNECT_TIMEOUT - 0.5
    assert elapsed < _ATTEMPT_LIMIT


async def test_several_silent_hosts_wait_once(hass, socket_enabled) -> None:
    """Four offline devices cost one connect, because Home Assistant sets them up together."""
    entries = []
    with silent_port() as first, silent_port() as second, silent_port() as third, silent_port() as fourth:
        for index, port in enumerate((first, second, third, fourth)):
            entry = MockConfigEntry(
                domain=DOMAIN,
                data={CONF_HOST: "127.0.0.1", CONF_PORT: port},
                unique_id=f"aa:bb:cc:dd:ee:{index:02x}",
            )
            entry.add_to_hass(hass)
            entries.append(entry)
        started = time.monotonic()
        ready = await asyncio.wait_for(
            asyncio.gather(*(hass.config_entries.async_setup(entry.entry_id) for entry in entries)),
            timeout=_ATTEMPT_LIMIT,
        )
        elapsed = time.monotonic() - started
    assert ready == [False, False, False, False]
    assert [entry.state for entry in entries] == [ConfigEntryState.SETUP_RETRY] * 4
    assert elapsed >= CONNECT_TIMEOUT - 0.5
    assert elapsed < _ATTEMPT_LIMIT


async def test_an_offline_host_is_not_tried_again_immediately(hass, monkeypatch) -> None:
    """A refused connection is one attempt. Home Assistant's next try is not within 0.3 seconds."""
    calls = 0

    async def refuse(self) -> None:
        nonlocal calls
        calls += 1
        raise MoonLightConnectionError("refused")

    monkeypatch.setattr(MoonLightClient, "async_get_system", refuse)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: HOST, CONF_PORT: PORT}, unique_id=MAC)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.3)
    assert calls == 1
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_an_offline_reload_keeps_the_registry_rows(hass, aioclient_mock) -> None:
    """A start while the host is down does not load the platforms, so the saved rows stay."""
    entry = await _setup(hass, aioclient_mock)
    light = _entity_id(hass, "light", f"{MAC}_light")
    assert light is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"http://{HOST}:{PORT}/api/system",
        exc=aiohttp.ClientConnectionError("refused"),
    )
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(light) is not None
    assert entry.state is ConfigEntryState.SETUP_RETRY


def test_device_info_is_read_by_attribute() -> None:
    """2026.12 reports a deprecated mapping by walking the stack. That walk is the hot path."""

    class Device:
        identifiers = {("moonlight", "aa:bb")}

        def as_dict(self) -> dict[str, object]:
            return {"identifiers": self.identifiers}

        def __contains__(self, key: object) -> bool:
            raise AssertionError(key)

        def __getitem__(self, key: str) -> object:
            raise AssertionError(key)

    class Child(Device):
        parent_device_id = "parent"

    assert _device_identifiers(Device()) == {("moonlight", "aa:bb")}
    assert _device_is_child(Device()) is False
    assert _device_is_child(Child()) is True
    assert _device_kwargs(Device()) == {"identifiers": {("moonlight", "aa:bb")}}


async def test_a_burst_of_unknown_patches_asks_for_the_tree_once(hass, aioclient_mock, moonlight_ws) -> None:
    """Twenty patches for a missing control send one resync. A command, and a later patch, each send another."""
    entry = await _setup(hass, aioclient_mock)
    moonlight_ws.sent.clear()
    message = WSMessage(
        WSMsgType.TEXT,
        json.dumps({"patch": [{"path": "Missing/speed", "value": 1}]}),
        None,
    )
    coordinator = entry.runtime_data
    for _ in range(20):
        await coordinator._async_handle(coordinator._ws, message)
    resyncs = [item for item in moonlight_ws.sent if isinstance(item, dict) and "resync" in item]
    assert len(resyncs) == 1
    # A command's refresh is not held back by that limit.
    await coordinator.async_refresh_tree()
    resyncs = [item for item in moonlight_ws.sent if isinstance(item, dict) and "resync" in item]
    assert len(resyncs) == 2
    # Once the second has passed, a new unknown patch asks again.
    coordinator._resync_not_before = 0
    await coordinator._async_handle(coordinator._ws, message)
    resyncs = [item for item in moonlight_ws.sent if isinstance(item, dict) and "resync" in item]
    assert len(resyncs) == 3


async def test_unload_closes_the_socket(hass, aioclient_mock, moonlight_ws) -> None:
    """Unload closes the socket."""
    entry = await _setup(hass, aioclient_mock)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert moonlight_ws.closed is True


async def test_a_dropped_socket_marks_entities_unavailable(hass, aioclient_mock, moonlight_ws) -> None:
    """A close makes the light unavailable and the Connected sensor off."""
    await _setup(hass, aioclient_mock)
    state = hass.states.get("light.mm_abcd_control_light")
    assert state is not None
    assert state.state == "on"
    moonlight_ws.feed_close()
    await hass.async_block_till_done()
    assert hass.states.get("light.mm_abcd_control_light").state == "unavailable"
    assert hass.states.get("binary_sensor.mm_abcd_connected").state == "off"



async def test_a_document_answering_an_older_subscription_keeps_the_pages_it_did_not_name(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Effects is turned on after the socket subscribed.

    The Control-only document answers that older frame, so Effects and its rows stay.
    """
    entry = await _setup(hass, aioclient_mock)
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    hass.config_entries.async_update_entry(entry, options={"show_effects": True})
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()
    speed = registry.async_get_entity_id("number", DOMAIN, f"{MAC}_Pulse_speed")
    assert speed is not None
    moonlight_ws.feed(_named_pages("Control"))
    await hass.async_block_till_done()
    assert "Effects" in coordinator.data.modules
    speed_id = f"{MAC}_Pulse_speed"
    assert registry.async_get_entity_id("number", DOMAIN, speed_id) == speed
    assert hass.states.get(speed).state == "60.0"


async def test_side_nav_devices_carry_the_instance_name(hass, aioclient_mock, moonlight_ws) -> None:
    """Two MoonLight devices show "<name> Control" and "<name> Effects", so their lights and cards tell apart."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = dr.async_get(hass)
    for root in ("Control", "Layouts", "Effects", "Drivers", "System"):
        device = registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_{root}"), entry.entry_id)
        assert device is not None
        assert device.name == f"MM-abcd {root}"
    light = _entity_id(hass, "light", f"{MAC}_light")
    assert light == "light.mm_abcd_control_light"
    assert hass.states.get(light).attributes["friendly_name"] == "MM-abcd Control Light"


async def test_entity_ids_carry_the_instance_name_once(hass, aioclient_mock, moonlight_ws) -> None:
    """Every entity id starts with the instance name once, on every platform including the preset pads."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    ids = {row.entity_id for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert {
        "binary_sensor.mm_abcd_connected",
        "light.mm_abcd_control_light",
        "select.mm_abcd_control_look",
        "sensor.mm_abcd_effects_effect_types",
    } <= ids
    assert any(entity_id.startswith("button.mm_abcd_control_4_preset_") for entity_id in ids)
    assert not {entity_id for entity_id in ids if not entity_id.split(".", 1)[1].startswith("mm_abcd_")}
    assert not {entity_id for entity_id in ids if "mm_abcd_mm_abcd" in entity_id or "mm_abcd_control_mm_abcd" in entity_id}


async def test_a_custom_instance_name_leads_every_entity_id(hass, aioclient_mock, moonlight_ws) -> None:
    """The instance name the user gives the device is the one the ids and friendly names start with."""
    body = system()
    body["name"] = "Desk"
    await _setup(hass, aioclient_mock, system_body=body, options=PIPELINE)
    assert _entity_id(hass, "light", f"{MAC}_light") == "light.desk_control_light"
    assert _entity_id(hass, "binary_sensor", f"{MAC}_connected") == "binary_sensor.desk_connected"
    assert hass.states.get("light.desk_control_light").attributes["friendly_name"] == "Desk Control Light"


async def test_a_renamed_instance_renames_its_side_nav_devices(hass, aioclient_mock, moonlight_ws) -> None:
    """A device the user has not renamed takes the instance name when the document carries a new one."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    coordinator = entry.runtime_data
    coordinator.data.system["name"] = "Desk"
    coordinator.async_ensure_devices()
    registry = dr.async_get(hass)
    endpoint = registry.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    assert endpoint.name == "Desk"
    control = registry.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Control"), entry.entry_id)
    assert control.name == "Desk Control"
    assert control.name_by_user is None

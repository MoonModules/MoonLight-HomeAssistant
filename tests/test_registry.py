"""What the user owns in Home Assistant and what the device owns, across more than one device."""

from __future__ import annotations

from copy import deepcopy

import pytest
from custom_components.moonlight.client import MoonLightClient
from custom_components.moonlight.const import DOMAIN
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import HOST, MAC, PORT, as_form, mock_device, settle_entry, state, system
from .fake_ws import FakeWebSocket
from .test_init import PIPELINE, _setup

SECOND_HOST = "192.0.2.11"
SECOND_MAC = "aa:bb:cc:dd:ee:11"

# Every option the options flow asks for. The pages are off and expert mode is off unless a test turns one on.
OPTIONS = {
    "lite_mode": "auto",
    "show_layouts": False,
    "show_effects": False,
    "show_drivers": False,
    "show_system": False,
    "show_files": False,
    "show_network": False,
    "show_devices": False,
    "show_services": False,
    "show_firmware": False,
    "show_other": False,
    "expert_mode": False,
}


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


def _rows(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {
        row.unique_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


@pytest.fixture
def sockets(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeWebSocket]:
    """One socket per device, so a frame for one device reaches only that device."""
    opened = {HOST: FakeWebSocket(), SECOND_HOST: FakeWebSocket()}

    async def _connect(self: MoonLightClient, *, heartbeat: float | None = None) -> FakeWebSocket:
        return opened[self.host]

    monkeypatch.setattr(MoonLightClient, "ws_connect", _connect)
    return opened


async def _setup_second(
    hass: HomeAssistant, aioclient_mock, options: dict | None = None
) -> MockConfigEntry:
    """A second MoonLight device on another address, with its own MAC and name."""
    body = system()
    body["mac"] = SECOND_MAC
    body["name"] = "MM-1234"
    mock_device(aioclient_mock, host=SECOND_HOST, system_body=body)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: SECOND_HOST, CONF_PORT: PORT},
        options=options or {},
        unique_id=SECOND_MAC,
        title="MM-1234",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle_entry(hass, entry)
    return entry


async def test_two_devices_keep_separate_devices_entities_and_state(
    hass, aioclient_mock, sockets
) -> None:
    """Two devices with the same modules and controls share no device, entity or value."""
    first = await _setup(hass, aioclient_mock, options=PIPELINE)
    second = await _setup_second(hass, aioclient_mock, options=PIPELINE)
    first_rows, second_rows = _rows(hass, first), _rows(hass, second)
    assert first_rows and second_rows
    assert first_rows.isdisjoint(second_rows)
    assert all(row.startswith(MAC) for row in first_rows)
    assert all(row.startswith(SECOND_MAC) for row in second_rows)
    devices = dr.async_get(hass)
    for entry, mac in ((first, MAC), (second, SECOND_MAC)):
        endpoint = devices.async_get_device_by_identifier((DOMAIN, mac), entry.entry_id)
        effects = devices.async_get_child_device_by_identifier(
            (DOMAIN, f"{mac}_Effects"), entry.entry_id
        )
        assert endpoint is not None
        assert effects is not None
        assert effects.parent_device_id == endpoint.id
    first_speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    second_speed = _entity_id(hass, "number", f"{SECOND_MAC}_Pulse_speed")
    assert first_speed != second_speed
    sockets[HOST].feed({"patch": [{"path": "Pulse/speed", "value": 12}]})
    await hass.async_block_till_done()
    assert hass.states.get(first_speed).state == "12.0"
    assert hass.states.get(second_speed).state == "60.0"


async def test_unloading_one_device_leaves_the_other_running(hass, aioclient_mock, sockets) -> None:
    """The first device goes unavailable. The second keeps its value and stays available."""
    first = await _setup(hass, aioclient_mock, options=PIPELINE)
    await _setup_second(hass, aioclient_mock, options=PIPELINE)
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id(hass, "number", f"{MAC}_Pulse_speed")).state == "unavailable"
    assert hass.states.get(_entity_id(hass, "number", f"{SECOND_MAC}_Pulse_speed")).state == "60.0"


async def test_an_action_reaches_only_the_device_it_targets(hass, aioclient_mock, sockets) -> None:
    """`set_control` on the second device's page posts to the second address alone."""
    await _setup(hass, aioclient_mock, options=PIPELINE)
    second = await _setup_second(hass, aioclient_mock, options=PIPELINE)
    for host in (HOST, SECOND_HOST):
        aioclient_mock.post(f"http://{host}:{PORT}/api/control", json={"ok": True})
    effects = dr.async_get(hass).async_get_child_device_by_identifier(
        (DOMAIN, f"{SECOND_MAC}_Effects"), second.entry_id
    )
    await hass.services.async_call(
        DOMAIN,
        "set_control",
        {"device_id": effects.id, "module": "Pulse", "control": "speed", "value": "40"},
        blocking=True,
    )
    posted = [
        str(call[1])
        for call in aioclient_mock.mock_calls
        if str(call[0]).lower() == "post" and str(call[1]).endswith("/api/control")
    ]
    assert posted == [f"http://{SECOND_HOST}/api/control"]


async def test_a_users_entity_choices_survive_a_document_and_a_reload(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """A name, an entity id and a hidden flag the user set stay where the user put them."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    registry.async_update_entity(
        speed,
        new_entity_id="number.desk_speed",
        name="Desk speed",
        hidden_by=er.RegistryEntryHider.USER,
    )
    await hass.async_block_till_done()
    body = state()
    effects = next(module for module in body["modules"] if module["name"] == "Effects")
    pulse = effects["children"][0]["children"][0]
    next(item for item in pulse["controls"] if item["name"] == "speed")["value"] = 12
    moonlight_ws.feed(body)
    await hass.async_block_till_done()
    assert hass.states.get("number.desk_speed").state == "12.0"
    assert hass.states.get("number.desk_speed").name == "Desk speed"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    row = registry.async_get(_entity_id(hass, "number", f"{MAC}_Pulse_speed"))
    assert row.entity_id == "number.desk_speed"
    assert row.name == "Desk speed"
    assert row.hidden_by is er.RegistryEntryHider.USER


async def test_a_row_the_device_no_longer_provides_is_removed_at_load(hass, aioclient_mock) -> None:
    """A control removed while Home Assistant was stopped leaves no row behind after the next load."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    registry.async_get_or_create("number", DOMAIN, f"{MAC}_Pulse_gone", config_entry=entry)
    assert _entity_id(hass, "number", f"{MAC}_Pulse_gone") is not None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_id(hass, "number", f"{MAC}_Pulse_gone") is None
    assert _entity_id(hass, "number", f"{MAC}_Pulse_speed") is not None


async def test_a_page_turned_off_and_on_again_restores_the_users_name(hass, aioclient_mock) -> None:
    """A page that is off has no device and no rows. Turning it on again gives the user's name back."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    registry.async_update_entity(
        _entity_id(hass, "number", f"{MAC}_Pulse_speed"), name="Desk speed"
    )
    hass.config_entries.async_update_entry(entry, options={**PIPELINE, "show_effects": False})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_id(hass, "number", f"{MAC}_Pulse_speed") is None
    assert _entity_id(hass, "sensor", f"{MAC}_effect_types") is None
    assert _entity_id(hass, "binary_sensor", f"{MAC}_connected") is not None
    hass.config_entries.async_update_entry(entry, options=PIPELINE)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(_entity_id(hass, "number", f"{MAC}_Pulse_speed")).name == "Desk speed"


async def test_the_light_follows_the_control_page_when_it_appears(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Home Assistant reads device info when an entity is added, so the registry row is moved."""
    body = state()
    body["modules"] = [module for module in body["modules"] if module["name"] != "Control"]
    entry = await _setup(hass, aioclient_mock, state_body=body)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    light = _entity_id(hass, "light", f"{MAC}_light")
    endpoint = devices.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    assert registry.async_get(light).device_id == endpoint.id
    moonlight_ws.feed(state())
    await hass.async_block_till_done()
    control = devices.async_get_child_device_by_identifier(
        (DOMAIN, f"{MAC}_Control"), entry.entry_id
    )
    assert control is not None
    assert registry.async_get(light).device_id == control.id


async def test_a_module_that_moves_takes_its_entities_to_the_new_page(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Pulse moves from Effects to Drivers, and its controls move to the Drivers device."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    effects = devices.async_get_child_device_by_identifier(
        (DOMAIN, f"{MAC}_Effects"), entry.entry_id
    )
    drivers = devices.async_get_child_device_by_identifier(
        (DOMAIN, f"{MAC}_Drivers"), entry.entry_id
    )
    assert registry.async_get(speed).device_id == effects.id
    body = state()
    modules = {module["name"]: module for module in body["modules"]}
    layer = modules["Effects"]["children"][0]
    modules["Drivers"]["children"] = layer["children"]
    layer["children"] = []
    moonlight_ws.feed(body)
    await hass.async_block_till_done()
    assert registry.async_get(speed).device_id == drivers.id


async def test_the_users_entry_title_is_not_overwritten(hass, aioclient_mock, moonlight_ws) -> None:
    """The title is the user's. A document from the device neither renames it nor reloads the entry."""
    entry = await _setup(hass, aioclient_mock, title="Desk")
    coordinator = entry.runtime_data
    moonlight_ws.feed(state())
    await hass.async_block_till_done()
    assert entry.title == "Desk"
    assert entry.runtime_data is coordinator


async def test_a_device_rename_follows_and_a_user_rename_stays(hass, aioclient_mock) -> None:
    """The device registry name follows the device. `name_by_user` is never written."""
    entry = await _setup(hass, aioclient_mock)
    devices = dr.async_get(hass)
    endpoint = devices.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    devices.async_update_device(endpoint.id, name_by_user="Desk")
    entry.runtime_data.data.system["name"] = "MM-new"
    entry.runtime_data.async_sync_devices()
    endpoint = devices.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    assert endpoint.name == "MM-new"
    assert endpoint.name_by_user == "Desk"


async def test_changed_options_reload_the_entry(hass, aioclient_mock) -> None:
    """The options flow reloads the entry once, and only when an option changed."""
    entry = await _setup(hass, aioclient_mock, options=dict(OPTIONS))
    coordinator = entry.runtime_data
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], as_form(OPTIONS))
    await hass.async_block_till_done()
    assert entry.runtime_data is coordinator
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], as_form({**OPTIONS, "show_effects": True})
    )
    await hass.async_block_till_done()
    assert entry.options["show_effects"] is True
    assert entry.runtime_data is not coordinator


async def test_a_moved_module_keeps_disabled_and_renamed_entities_when_its_old_root_is_removed(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Pulse moves off a removed root in one document. Enabled and disabled rows move before that root is pruned."""
    initial = state()
    effects = next(module for module in initial["modules"] if module["name"] == "Effects")
    pulse_tree = effects["children"][0]["children"]
    effects["children"][0]["children"] = []
    initial["modules"].append(
        {"name": "Sandbox", "type": "Sandbox", "role": "generic", "enabled": True, "children": pulse_tree}
    )
    opts = {**PIPELINE, "show_other": True, "show_system": True}
    entry = await _setup(hass, aioclient_mock, state_body=initial, options=opts)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    sandbox = devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Sandbox"), entry.entry_id)
    drivers = devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Drivers"), entry.entry_id)
    assert sandbox is not None
    speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    advanced = _entity_id(hass, "number", f"{MAC}_Pulse_advanced")
    assert registry.async_get(advanced).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registry.async_get(speed).device_id == sandbox.id
    assert registry.async_get(advanced).device_id == sandbox.id
    registry.async_update_entity(speed, new_entity_id="number.custom_speed", name="Custom Speed")
    registry.async_update_entity(advanced, new_entity_id="number.custom_advanced", name="Custom Advanced")
    await hass.async_block_till_done()

    moved = state()
    moved_modules = {module["name"]: module for module in moved["modules"]}
    moved_modules["Drivers"]["children"] = moved_modules["Effects"]["children"]
    moved_modules["Effects"]["children"] = []
    moonlight_ws.feed(moved)
    await hass.async_block_till_done()

    assert devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Sandbox"), entry.entry_id) is None
    speed_row = registry.async_get("number.custom_speed")
    advanced_row = registry.async_get("number.custom_advanced")
    assert speed_row is not None
    assert speed_row.device_id == drivers.id
    assert speed_row.name == "Custom Speed"
    assert hass.states.get("number.custom_speed").state == "60.0"
    assert advanced_row is not None
    assert advanced_row.device_id == drivers.id
    assert advanced_row.name == "Custom Advanced"
    assert advanced_row.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert advanced_row.original_name == "Layer · Pulse · Advanced"


async def test_the_light_survives_the_control_page_disappearing_and_reappearing(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """When Control disappears, the light moves back to the endpoint instead of leaving with Control's device."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    endpoint = devices.async_get_device_by_identifier((DOMAIN, MAC), entry.entry_id)
    control = devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Control"), entry.entry_id)
    light = _entity_id(hass, "light", f"{MAC}_light")
    registry.async_update_entity(light, new_entity_id="light.living_room", name="Living Room")
    await hass.async_block_till_done()
    assert registry.async_get("light.living_room").device_id == control.id

    without_control = state()
    without_control["modules"] = [m for m in without_control["modules"] if m["name"] != "Control"]
    moonlight_ws.feed(without_control)
    await hass.async_block_till_done()

    assert devices.async_get_child_device_by_identifier((DOMAIN, f"{MAC}_Control"), entry.entry_id) is None
    assert _entity_id(hass, "select", f"{MAC}_look") is None
    assert _entity_id(hass, "button", f"{MAC}_pad_1") is None
    row = registry.async_get("light.living_room")
    assert row is not None
    assert row.device_id == endpoint.id
    assert row.name == "Living Room"
    assert hass.states.get("light.living_room").state == "on"

    # Even while disabled by the user, the light's row follows Control back when Control reappears.
    registry.async_update_entity("light.living_room", disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    moonlight_ws.feed(state())
    await hass.async_block_till_done()
    recreated_control = devices.async_get_child_device_by_identifier(
        (DOMAIN, f"{MAC}_Control"), entry.entry_id
    )
    assert recreated_control is not None
    assert registry.async_get("light.living_room").device_id == recreated_control.id


async def test_control_changing_platform_replaces_old_domain_row_live_and_at_load(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """A control becoming read-only moves from number to sensor, and flipping back restores its number name."""
    entry = await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    registry.async_update_entity(speed, new_entity_id="number.pulse_rate", name="Pulse Rate")
    await hass.async_block_till_done()

    ro_body = state()
    effects = next(m for m in ro_body["modules"] if m["name"] == "Effects")
    speed_ctrl = next(c for c in effects["children"][0]["children"][0]["controls"] if c["name"] == "speed")
    speed_ctrl["readonly"] = True
    moonlight_ws.feed(ro_body)
    await hass.async_block_till_done()

    assert _entity_id(hass, "number", f"{MAC}_Pulse_speed") is None
    assert hass.states.get("number.pulse_rate") is None
    sensor_speed = _entity_id(hass, "sensor", f"{MAC}_Pulse_speed")
    assert sensor_speed is not None
    assert hass.states.get(sensor_speed).state == "60"

    moonlight_ws.feed(state())
    await hass.async_block_till_done()
    assert _entity_id(hass, "sensor", f"{MAC}_Pulse_speed") is None
    assert _entity_id(hass, "number", f"{MAC}_Pulse_speed") == "number.pulse_rate"
    assert registry.async_get("number.pulse_rate").name == "Pulse Rate"
    assert hass.states.get("number.pulse_rate").state == "60.0"

    # A stale row from another platform left while HA was stopped is also cleaned up on load.
    registry.async_get_or_create("select", DOMAIN, f"{MAC}_Pulse_speed", config_entry=entry)
    assert _entity_id(hass, "select", f"{MAC}_Pulse_speed") is not None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_id(hass, "select", f"{MAC}_Pulse_speed") is None
    assert _entity_id(hass, "number", f"{MAC}_Pulse_speed") == "number.pulse_rate"


async def test_rapid_remove_and_readd_without_yielding_restores_user_choices(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Two back-to-back frames that remove and re-add an effect keep custom ids, areas and disabled flags."""
    await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    area = ar.async_get(hass).async_create("Studio")
    speed = _entity_id(hass, "number", f"{MAC}_Pulse_speed")
    mirror = _entity_id(hass, "switch", f"{MAC}_Pulse_mirror")
    registry.async_update_entity(
        speed, new_entity_id="number.studio_speed", name="Studio Speed", area_id=area.id
    )
    registry.async_update_entity(mirror, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()

    removed = state()
    next(m for m in removed["modules"] if m["name"] == "Effects")["children"][0]["children"] = []
    readded = state()
    pulse = next(m for m in readded["modules"] if m["name"] == "Effects")["children"][0]["children"][0]
    next(c for c in pulse["controls"] if c["name"] == "speed")["value"] = 99

    moonlight_ws.feed(removed)
    moonlight_ws.feed(readded)
    await hass.async_block_till_done()

    row = registry.async_get("number.studio_speed")
    assert row is not None
    assert row.name == "Studio Speed"
    assert row.area_id == area.id
    assert hass.states.get("number.studio_speed").state == "99.0"
    mirror_row = registry.async_get(_entity_id(hass, "switch", f"{MAC}_Pulse_mirror"))
    assert mirror_row.disabled_by is er.RegistryEntryDisabler.USER
    assert hass.states.get(mirror_row.entity_id) is None


async def test_user_deleting_a_disabled_entity_in_ha_does_not_resurrect_on_patches(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """A disabled entity removed from the registry stays absent across patches and moves until re-added on device."""
    await _setup(hass, aioclient_mock, options=PIPELINE)
    registry = er.async_get(hass)
    advanced = _entity_id(hass, "number", f"{MAC}_Pulse_advanced")
    registry.async_remove(advanced)
    await hass.async_block_till_done()
    assert _entity_id(hass, "number", f"{MAC}_Pulse_advanced") is None

    moonlight_ws.feed({"patch": [{"path": "Pulse/speed", "value": 75}]})
    moved = state()
    modules = {m["name"]: m for m in moved["modules"]}
    modules["Drivers"]["children"] = modules["Effects"]["children"][0]["children"]
    modules["Effects"]["children"][0]["children"] = []
    moonlight_ws.feed(moved)
    await hass.async_block_till_done()
    assert _entity_id(hass, "number", f"{MAC}_Pulse_advanced") is None

    # Removing Pulse on the device and adding it back registers its controls fresh.
    modules["Drivers"]["children"] = []
    moonlight_ws.feed(moved)
    moonlight_ws.feed(state())
    await hass.async_block_till_done()
    assert _entity_id(hass, "number", f"{MAC}_Pulse_advanced") is not None


async def test_presets_status_and_sensor_units_update_live(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Pads, @status patches and sensor unit changes reconcile cleanly without stale metadata."""
    opts = {**PIPELINE, "show_system": True}
    await _setup(hass, aioclient_mock, options=opts)
    registry = er.async_get(hass)

    # Disable pad 1, rename look 1 and add look 2 via patch; disabled pad 1 updates original_name, pad 2 appears.
    pad1 = _entity_id(hass, "button", f"{MAC}_pad_1")
    registry.async_update_entity(pad1, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    moonlight_ws.feed(
        {
            "patch": [
                {
                    "path": "Control/presets",
                    "value": [
                        {"id": 1, "name": "Aurora", "roles": ["effects"], "active": False},
                        {"id": 3, "name": "Ember", "roles": ["effects"], "active": True},
                    ],
                }
            ]
        }
    )
    await hass.async_block_till_done()
    assert registry.async_get(pad1).original_name == "4 Preset 1 · Aurora"
    pad2 = _entity_id(hass, "button", f"{MAC}_pad_2")
    assert pad2 is not None
    look = _entity_id(hass, "select", f"{MAC}_look")
    assert hass.states.get(look).state == "Ember"

    # Dynamic @status created, renamed, cleared, and restored via patch keeps ordinal and custom name.
    moonlight_ws.feed(
        {
            "patch": [
                {"path": "Pulse/@status", "value": "clipping"},
                {"path": "Pulse/@severity", "value": "warning"},
            ]
        }
    )
    await hass.async_block_till_done()
    pulse_status = _entity_id(hass, "sensor", f"{MAC}_Pulse_@status")
    assert pulse_status is not None
    assert hass.states.get(pulse_status).state == "clipping"
    assert hass.states.get(pulse_status).attributes["severity"] == "warning"
    assert hass.states.get(pulse_status).attributes["ordinal"] == 10_001
    registry.async_update_entity(pulse_status, name="Pulse Fault")
    # Firmware sends an empty string when a module clears its status.
    moonlight_ws.feed({"patch": [{"path": "Pulse/@status", "value": ""}]})
    await hass.async_block_till_done()
    assert _entity_id(hass, "sensor", f"{MAC}_Pulse_@status") is None
    moonlight_ws.feed({"patch": [{"path": "Pulse/@status", "value": "ok"}]})
    await hass.async_block_till_done()
    restored_status = _entity_id(hass, "sensor", f"{MAC}_Pulse_@status")
    assert registry.async_get(restored_status).name == "Pulse Fault"

    # Sensor changing from numeric display-int (dBm) to text display does not fail numeric validation.
    updated = state()
    sys_mod = next(m for m in updated["modules"] if m["name"] == "System")
    sys_mod["controls"] = [
        {"name": "deviceName", "type": "text", "value": "MM-abcd"},
        {"name": "rssi", "type": "display", "value": "ethernet", "readonly": True},
    ]
    moonlight_ws.feed(updated)
    await hass.async_block_till_done()
    rssi = _entity_id(hass, "sensor", f"{MAC}_System_rssi")
    assert hass.states.get(rssi).state == "ethernet"


async def test_grid_pad_slots_and_truncated_subscriptions_keep_entities(
    hass, aioclient_mock, moonlight_ws
) -> None:
    """Grid slot numbers stay pinned across earlier rows, and outlines beyond the eight names a Lite entry keeps keep their controls."""
    full_state = state()
    presets = next(c for c in full_state["modules"][0]["controls"] if c["name"] == "presets")
    presets["value"] = [
        {"id": 7, "slot": 4, "name": "Ember", "roles": ["effects"], "active": True},
    ]
    for root_name in ("Files", "Network", "Services", "Firmware", "Extra"):
        full_state["modules"].append(
            {
                "name": root_name,
                "type": root_name,
                "role": "generic",
                "enabled": True,
                "respectsEnabled": False,
                "controls": [{"name": "info", "type": "display", "value": root_name, "readonly": True}],
            }
        )
    # Lite leaves out System and Devices. Control, Drivers, Layouts, Effects, Network, Services, Firmware and
    # Files fill the eight names, so Extra, the ninth, is the outline.
    all_on = {
        "lite_mode": "on",
        "show_layouts": True,
        "show_effects": True,
        "show_drivers": True,
        "show_network": True,
        "show_services": True,
        "show_firmware": True,
        "show_other": True,
    }
    mock_device(aioclient_mock, state_body=full_state)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: HOST, CONF_PORT: PORT},
        options=all_on,
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle_entry(hass, entry)

    registry = er.async_get(hass)
    pad5 = _entity_id(hass, "button", f"{MAC}_pad_5")
    assert pad5 is not None
    registry.async_update_entity(pad5, new_entity_id="button.ember_pad", name="Ember Pad")
    extra_info = _entity_id(hass, "sensor", f"{MAC}_Extra_info")
    assert extra_info is not None

    # Firmware keeps only the first eight subscribed roots and sends Extra as an outline;
    # meanwhile a driver preset is saved on slot 0 ahead of Ember on slot 4.
    outline_doc = deepcopy(full_state)
    outline_presets = next(c for c in outline_doc["modules"][0]["controls"] if c["name"] == "presets")
    outline_presets["value"] = [
        {"id": 9, "slot": 0, "name": "Pins", "roles": ["driver"], "active": False},
        {"id": 7, "slot": 4, "name": "Ember", "roles": ["effects"], "active": True},
    ]
    for mod in outline_doc["modules"]:
        if mod["name"] == "Extra":
            mod.pop("controls", None)
    moonlight_ws.feed(outline_doc)
    await hass.async_block_till_done()

    assert _entity_id(hass, "button", f"{MAC}_pad_5") == "button.ember_pad"
    assert registry.async_get("button.ember_pad").name == "Ember Pad"
    assert _entity_id(hass, "sensor", f"{MAC}_Extra_info") == extra_info
    assert hass.states.get(extra_info).state == "Extra"

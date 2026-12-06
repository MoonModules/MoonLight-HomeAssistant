"""Config entry setup. One entry is one MoonLight endpoint."""

from __future__ import annotations

import hashlib
from pathlib import Path

from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL, add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import AnyDeviceEntry

from .const import DOMAIN, PLATFORMS
from .coordinator import MoonLightConfigEntry, MoonLightCoordinator
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_CARDS = "cards"
_CARD_URL = "/moonlight/moonlight-cards.js"


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the actions and the Lovelace cards."""
    async_setup_services(hass)
    if not await _async_register_cards(hass):
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _async_register_on_start)
    return True


async def _async_register_on_start(event: Event) -> None:
    """The HTTP server and the frontend are up, so the cards can be served."""
    await _async_register_cards(event.hass)


async def _async_register_cards(hass: HomeAssistant) -> bool:
    """Serve the Basic, Pro and Effects cards, and ask the frontend to load them.

    False when the HTTP server or the frontend is not ready yet.
    """
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(_CARDS):
        return True
    if hass.http is None or DATA_EXTRA_MODULE_URL not in hass.data:
        return False
    path = Path(__file__).parent / "www" / "moonlight-cards.js"
    # The same address stays in the service worker's file cache. A changed file is a new
    # address, so the next page load fetches that file and leaves every other cached file.
    content = await hass.async_add_executor_job(path.read_bytes)
    digest = hashlib.sha256(content).hexdigest()[:16]
    await hass.http.async_register_static_paths([StaticPathConfig(_CARD_URL, str(path), False)])
    add_extra_js_url(hass, f"{_CARD_URL}?v={digest}")
    store[_CARDS] = True
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MoonLightConfigEntry) -> bool:
    """Read the tree once, then register the devices and open the socket.

    The read is the same wait WLED uses. It yields, so other tasks run. A host that does
    not answer raises `ConfigEntryNotReady`. Home Assistant retries that after startup.
    """
    coordinator = MoonLightCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_ensure_devices()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_prune_devices()
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MoonLightConfigEntry) -> bool:
    """Close the socket and unload the platforms."""
    await entry.runtime_data.async_shutdown()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MoonLightConfigEntry, device_entry: AnyDeviceEntry
) -> bool:
    """Allow removing a side-nav device whose root module is gone or hidden. The endpoint stays."""
    coordinator = entry.runtime_data
    prefix = f"{coordinator.mac}_"
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if identifier == coordinator.mac:
            return False
        if identifier.startswith(prefix):
            name = identifier.removeprefix(prefix)
            return name not in coordinator.data.modules or not coordinator.section_enabled(name)
        return True
    return False

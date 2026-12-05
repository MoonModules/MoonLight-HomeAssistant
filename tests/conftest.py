"""Shared fixtures. The socket is fake. HTTP is mocked per test."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from typing import Any

import pytest
from custom_components.moonlight.client import MoonLightClient
from custom_components.moonlight.config_flow import PAGE_KEYS, PAGES
from custom_components.moonlight.const import MOONLIGHT_API_VERSION

from .fake_ws import FakeWebSocket

pytest_plugins = "pytest_homeassistant_custom_component"


MAC = "aa:bb:cc:dd:ee:ff"
HOST = "192.0.2.10"
PORT = 80


@contextmanager
def silent_port() -> Iterator[int]:
    """A local port that never completes another TCP handshake.

    The listen queue is filled and left unaccepted, so the kernel drops further
    SYNs. A client waits until its own connect timeout.
    """
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    held: list[socket.socket] = []
    try:
        for _ in range(32):
            client = socket.socket()
            client.setblocking(False)
            try:
                client.connect(("127.0.0.1", port))
            except BlockingIOError:
                pass
            held.append(client)
        yield port
    finally:
        for client in held:
            client.close()
        server.close()


async def settle_entry(hass, entry) -> None:
    """Wait until the background read has published a tree and the socket is up.

    `async_setup_entry` returns before the device answers. A test that mocked the
    device calls this. A test that startup must not wait for the device does not.
    """
    coordinator = entry.runtime_data
    for _ in range(50):
        await hass.async_block_till_done()
        if coordinator.ready and coordinator.connected:
            task = coordinator._catalog_task
            if task is None or task.done():
                await hass.async_block_till_done()
                return
        await asyncio.sleep(0)
    raise AssertionError(f"MoonLight at {coordinator.host} did not publish a tree")


def mock_control(aioclient_mock) -> None:
    """`POST /api/control` answers ok. A write test calls this before the service."""
    aioclient_mock.post(f"http://{HOST}:{PORT}/api/control", json={"ok": True})


def control_posts(aioclient_mock) -> list[dict]:
    """Bodies posted to `/api/control`, in call order."""
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if str(call[0]).lower() == "post" and str(call[1]).endswith("/api/control")
    ]


def system() -> dict[str, Any]:
    """`GET /api/system` for the fixture device."""
    return {
        "name": "MM-abcd",
        "mac": MAC,
        "version": MOONLIGHT_API_VERSION,
        "board": "esp32",
        "chip": "esp32",
        "firmware": "firmware-esp32",
    }


def state() -> dict[str, Any]:
    """A small tree in side-nav order: Control, Layouts, Effects, Drivers, System."""
    return {
        "modules": [
            {
                "name": "Control",
                "type": "ControlModule",
                "role": "generic",
                "enabled": True,
                "controls": [
                    {"name": "display", "type": "display", "value": "MoonLight", "readonly": True, "displayStrip": True},
                    {"name": "switch1", "type": "bool", "value": True, "switchRow": True, "target": "Drivers.on"},
                    {"name": "switch2", "type": "bool", "value": False, "switchRow": True},
                    {
                        "name": "encoder1",
                        "type": "uint8",
                        "value": 0,
                        "min": 0,
                        "max": 255,
                        "encoder": True,
                        "target": "Drivers.palette",
                    },
                    {
                        "name": "encoder2",
                        "type": "uint8",
                        "value": 10,
                        "min": 0,
                        "max": 255,
                        "encoder": True,
                    },
                    {
                        "name": "fader1",
                        "type": "uint8",
                        "value": 128,
                        "min": 0,
                        "max": 255,
                        "fader": True,
                        "target": "Drivers.brightness",
                    },
                    {
                        "name": "fader2",
                        "type": "uint8",
                        "value": 40,
                        "min": 0,
                        "max": 255,
                        "fader": True,
                        "target": "Pulse.speed",
                    },
                    {
                        "name": "presets",
                        "type": "list",
                        "value": [
                            {"id": 1, "name": "Rainbow", "roles": ["effects"], "active": True},
                            {"id": 2, "name": "Pins", "roles": ["driver"], "active": False},
                        ],
                    },
                ],
            },
            {
                "name": "Layouts",
                "type": "Layouts",
                "role": "generic",
                "enabled": True,
                "children": [
                    {
                        "name": "Grid",
                        "type": "GridLayout",
                        "role": "layout",
                        "enabled": True,
                        "controls": [
                            {"name": "width", "type": "uint16", "value": 16, "min": 1, "max": 128}
                        ],
                    }
                ],
            },
            {
                "name": "Effects",
                "type": "Effects",
                "role": "generic",
                "enabled": True,
                "children": [
                    {
                        "name": "Layer",
                        "type": "Layer",
                        "role": "layer",
                        "enabled": True,
                        "status": "running",
                        "severity": "status",
                        "controls": [
                            {"name": "opacity", "type": "uint8", "value": 200, "min": 0, "max": 255}
                        ],
                        "children": [
                            {
                                "name": "Pulse",
                                "type": "PulseEffect",
                                "role": "effect",
                                "enabled": True,
                                "controls": [
                                    {"name": "speed", "type": "uint8", "value": 60, "min": 1, "max": 255},
                                    {"name": "mirror", "type": "bool", "value": False},
                                    {"name": "waveform", "type": "select", "value": 0, "options": ["sin", "tri"]},
                                    {"name": "note", "type": "text", "value": "hello"},
                                    {"name": "identify", "type": "button", "value": 0},
                                    {"name": "secret", "type": "password", "value": "aa"},
                                    {"name": "future", "type": "future-widget", "value": 1},
                                    {
                                        "name": "advanced",
                                        "type": "uint8",
                                        "value": 1,
                                        "min": 0,
                                        "max": 10,
                                        "minMode": 1,
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "name": "Drivers",
                "type": "Drivers",
                "role": "generic",
                "enabled": True,
                "controls": [
                    {"name": "on", "type": "bool", "value": True},
                    {"name": "brightness", "type": "uint8", "value": 128, "min": 0, "max": 255},
                    {
                        "name": "palette",
                        "type": "palette",
                        "value": "Rainbow",
                        "options": [{"name": "Rainbow"}, {"name": "Party"}],
                    },
                ],
            },
            {
                "name": "System",
                "type": "SystemModule",
                "role": "generic",
                "enabled": True,
                "respectsEnabled": False,
                "controls": [
                    {"name": "deviceName", "type": "text", "value": "MM-abcd"},
                    {"name": "rssi", "type": "display-int", "value": -60, "unit": "dBm", "readonly": True},
                ],
            },
        ]
    }


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load the integration from this repository."""
    yield


@pytest.fixture
def moonlight_ws() -> FakeWebSocket:
    """The socket the coordinator's client opens."""
    return FakeWebSocket()


@pytest.fixture(autouse=True)
def patch_websocket(monkeypatch: pytest.MonkeyPatch, moonlight_ws: FakeWebSocket):
    """Every client opens the fake socket."""

    async def _connect(self: MoonLightClient, *, heartbeat: float | None = None) -> FakeWebSocket:
        moonlight_ws.heartbeat = heartbeat
        return moonlight_ws

    monkeypatch.setattr(MoonLightClient, "ws_connect", _connect)


def types() -> dict[str, Any]:
    """`GET /api/types` for the fixture. The Effects card offers these names."""
    return {
        "types": [
            {"name": "Effects", "displayName": "Effects", "role": "generic", "acceptsChildRoles": "layer"},
            {
                "name": "Layer",
                "displayName": "Layer",
                "role": "layer",
                "acceptsChildRoles": "effect,modifier",
                "defaults": {"blendMode": 1, "opacity": 255},
            },
            {"name": "PulseEffect", "displayName": "Pulse", "role": "effect", "defaults": {"speed": 60}},
            {"name": "TextEffect", "displayName": "Text", "role": "effect", "defaults": {"text": "MoonLight", "speed": 30}},
            {"name": "RainbowEffect", "displayName": "Rainbow", "role": "effect"},
            {"name": "MirrorModifier", "displayName": "Mirror", "role": "modifier"},
        ]
    }


def as_form(options: dict[str, Any]) -> dict[str, Any]:
    """The options form as Home Assistant's frontend submits it: the pages nested in their section."""
    return {
        "lite_mode": options.get("lite_mode", "auto"),
        "expert_mode": options.get("expert_mode", False),
        PAGES: {key: options.get(key, False) for key in PAGE_KEYS},
    }


def mock_device(aioclient_mock, *, host: str = HOST, port: int = PORT, scheme: str = "http", system_body: dict | None = None, state_body: dict | None = None) -> None:
    """Stub the reads setup performs."""
    base = f"{scheme}://{host}:{port}"
    aioclient_mock.get(f"{base}/api/system", json=deepcopy(system_body if system_body is not None else system()))
    aioclient_mock.get(f"{base}/api/state", json=deepcopy(state_body if state_body is not None else state()))
    aioclient_mock.get(f"{base}/api/types", json=deepcopy(types()))

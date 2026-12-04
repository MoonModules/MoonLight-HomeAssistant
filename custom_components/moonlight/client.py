"""HTTP and WebSocket client for one MoonLight device.

Setup reads `/api/system` and `/api/state`. The MAC and the version are taken from
`/api/system` when it has them, and from the System and Firmware cards when it does not.
After that the WebSocket at `/ws` carries the live tree. A command is `POST /api/control`,
which returns the device's refusal. The socket does not answer a write.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import CONNECT_TIMEOUT, REQUEST_TIMEOUT, WEBSOCKET_MAX_BYTES
from .exceptions import MoonLightCommandError, MoonLightConnectionError, MoonLightResponseError

_COMMAND_STATUS = frozenset({400, 404, 409, 413})
# `sock_connect` ends a host that never accepts TCP. `total` still covers a slow body.
_TIMEOUT = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT, sock_connect=CONNECT_TIMEOUT)


def host_for_url(host: str) -> str:
    """Bracket an IPv6 address so it can sit in an `http://` URL."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


class MoonLightClient:
    """One device, reached through Home Assistant's shared aiohttp session."""

    def __init__(self, session: aiohttp.ClientSession, host: str, port: int, *, tls: bool = False) -> None:
        """Store the address. The session outlives this client.

        `tls` selects `https` and `wss`. An entry added before TLS was stored leaves it false.
        """
        self._session = session
        self.host = host
        self.port = port
        self.tls = tls

    def _url(self, path: str) -> str:
        scheme = "https" if self.tls else "http"
        return f"{scheme}://{host_for_url(self.host)}:{self.port}{path}"

    async def _async_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Perform one HTTP call and return the JSON body.

        A connection failure and a body that is not MoonLight's API are different errors,
        so the config flow can say which one the user hit.
        """
        url = self._url(path)
        try:
            async with self._session.request(
                method,
                url,
                json=body,
                timeout=_TIMEOUT,
            ) as response:
                text = await response.text()
                status = response.status
        except TimeoutError as err:
            raise MoonLightConnectionError(
                f"{self.host}:{self.port} did not answer within {REQUEST_TIMEOUT} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise MoonLightConnectionError(f"{self.host}:{self.port} is unreachable ({err})") from err
        try:
            payload: Any = json.loads(text) if text else {}
        except ValueError as err:
            raise MoonLightResponseError(f"{path} returned a body that is not JSON") from err
        if status >= 400:
            message = payload.get("error") if isinstance(payload, dict) else None
            detail = message if isinstance(message, str) and message else f"HTTP {status}"
            if status in _COMMAND_STATUS and isinstance(message, str) and message:
                raise MoonLightCommandError(message)
            if status >= 500:
                raise MoonLightConnectionError(f"{path} returned {detail}")
            raise MoonLightResponseError(f"{path} returned {detail}")
        if payload is not None and not isinstance(payload, dict):
            raise MoonLightResponseError(f"{path} returned JSON that is not an object")
        return payload

    async def async_get_system(self) -> dict[str, Any]:
        """`GET /api/system`. v6.0.0 and v7.0.0 omit `mac` and `version` here."""
        payload = await self._async_request("GET", "/api/system")
        if not isinstance(payload, dict):
            raise MoonLightResponseError("/api/system returned JSON that is not an object")
        return payload

    async def async_get_state(self) -> dict[str, Any]:
        """`GET /api/state`, the module tree with its controls."""
        payload = await self._async_request("GET", "/api/state")
        modules = payload.get("modules") if isinstance(payload, dict) else None
        if not isinstance(modules, list) or not modules:
            raise MoonLightResponseError(
                "/api/state has no modules. The device answered, but not with a MoonLight tree."
            )
        return payload

    async def async_get_types(self) -> list[dict[str, Any]]:
        """`GET /api/types`, every module type this build can create."""
        payload = await self._async_request("GET", "/api/types")
        types = payload.get("types") if isinstance(payload, dict) else None
        if not isinstance(types, list):
            raise MoonLightResponseError("/api/types has no types. The device answered, but not with a catalog.")
        return [item for item in types if isinstance(item, dict)]

    async def async_add_module(self, type_name: str, parent: str) -> str:
        """`POST /api/modules`. Returns the name the device gave the new module."""
        payload = await self._async_request(
            "POST",
            "/api/modules",
            {"type": type_name, "parent_id": parent},
        )
        name = payload.get("name") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not name:
            raise MoonLightResponseError("/api/modules did not return the new module's name.")
        return name

    async def async_delete_module(self, name: str) -> None:
        """`DELETE /api/modules/<name>`. The device removes that module and its children."""
        await self._async_request("DELETE", f"/api/modules/{quote(name, safe='')}")

    async def async_replace_module(self, name: str, type_name: str) -> None:
        """`POST /api/modules/<name>/replace`. The replacement starts from that type's defaults."""
        await self._async_request(
            "POST",
            f"/api/modules/{quote(name, safe='')}/replace",
            {"type": type_name},
        )

    async def async_patch_state(self, document: dict[str, Any]) -> None:
        """`PATCH /api/state`. A `$patch: replace` with no children removes those children."""
        await self._async_request("PATCH", "/api/state", document)

    async def async_set_control(self, module: str, control: str, value: Any) -> None:
        """`POST /api/control`. Raises `MoonLightCommandError` with the device's reason."""
        await self._async_request(
            "POST",
            "/api/control",
            {"module": module, "control": control, "value": value},
        )

    async def async_apply_list_row(self, module: str, control: str, row: str) -> None:
        """`POST /api/list/<module>/<control>/<row>/apply`. `row` is the stable id or the name."""
        path = (
            f"/api/list/{quote(module, safe='')}/{quote(control, safe='')}/"
            f"{quote(row, safe='')}/apply"
        )
        await self._async_request("POST", path)

    async def ws_connect(self, *, heartbeat: float | None) -> aiohttp.ClientWebSocketResponse:
        """Open `/ws`. `heartbeat` is set only when this firmware answers a ping.

        The `timeout` argument of `ws_connect` is the close timer. The shared session
        would otherwise allow 30 seconds to connect and five minutes overall. The limit
        around the call is the same 10 seconds as an HTTP call.
        """
        try:
            scheme = "wss" if self.tls else "ws"
            async with asyncio.timeout(REQUEST_TIMEOUT):
                return await self._session.ws_connect(
                    f"{scheme}://{host_for_url(self.host)}:{self.port}/ws",
                    heartbeat=heartbeat,
                    max_msg_size=WEBSOCKET_MAX_BYTES,
                )
        except TimeoutError as err:
            raise MoonLightConnectionError(
                f"WebSocket to {self.host}:{self.port} did not open within {REQUEST_TIMEOUT} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise MoonLightConnectionError(
                f"WebSocket to {self.host}:{self.port} did not open ({err})"
            ) from err

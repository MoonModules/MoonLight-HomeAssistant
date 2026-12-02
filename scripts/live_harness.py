"""The integration in a real Home Assistant core, against real MoonLight devices.

    .venv/bin/python scripts/live_harness.py HOST [HOST ...] [--seconds 20] [--configs a,b] [--out DIR]

HOST is a name or address with an optional port: `moonlight.local`, `192.0.2.10:8080`, `https://moonlight.local`.
Each host runs every configuration below, one entry at a time, and observes it for `--seconds`.
One JSON object per configuration goes to `<out>/<host>.jsonl`, the pytest output to `<out>/<host>.log`, and a
summary to the terminal. The exit status is non-zero when a configuration fails to set up, a device name or an
entity id does not carry the instance name once, or a pytest assertion fails.

What it measures per configuration: setup time, socket reconnects, frames and bytes by kind, the catalog read,
HTTP requests and the slow ones, device fps and free heap against the value before, every entity state against
a fresh `GET /api/state`, entities that are unavailable, the device and entity names, and (on two configurations)
the time for a command and its echo.

What it writes to a device: `Control.switch2`, turned over and restored, on the `default` and `all pages+other`
configurations. It does not format, reset or update anything.

It lives outside `tests/` because `tests/conftest.py` replaces the socket with a fake. The pytest module below is
collected only when this file is named on the command line, which this script does.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The plugin refuses to load after Home Assistant's recorder modules. Under pytest it is first; here it has to be.
from pytest_homeassistant_custom_component.plugins import _real_getaddrinfo  # isort: skip

import aiohttp
import pytest
import pytest_socket
from custom_components.moonlight.address import parse_address
from custom_components.moonlight.client import MoonLightClient, host_for_url
from custom_components.moonlight.const import CONF_TLS, DOMAIN
from custom_components.moonlight.coordinator import MoonLightCoordinator
from custom_components.moonlight.entity import control_unique_id
from custom_components.moonlight.models import nav_roots, parse_tree
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
from pytest_homeassistant_custom_component.common import MockConfigEntry

_LAYOUT = {"show_layouts": True, "show_effects": True, "show_drivers": True}
_ALL = {
    **_LAYOUT,
    "show_system": True,
    "show_files": True,
    "show_network": True,
    "show_devices": True,
    "show_services": True,
    "show_firmware": True,
}
CONFIGS: dict[str, dict[str, Any]] = {
    "default": {},
    "layouts+effects+drivers": dict(_LAYOUT),
    "system": {**_LAYOUT, "show_system": True},
    "devices": {**_LAYOUT, "show_devices": True},
    "system+devices": {**_LAYOUT, "show_system": True, "show_devices": True},
    "all pages+other": {**_ALL, "show_other": True},
    "all pages+expert": {**_ALL, "show_other": True, "expert_mode": True},
    "all pages, lite on": {**_ALL, "lite_mode": "on"},
    "all pages, lite off": {**_ALL, "lite_mode": "off"},
}
# Modules and controls whose value changes between two reads, so a state comparison would be noise.
_VOLATILE_MODULES = {
    "Stats", "System", "Network", "Devices", "File Manager", "WiFi", "Preview", "MoonShine",
    "Discovery", "Audio", "Pins", "Firmware", "MoonCloud",
}  # fmt: skip
_VOLATILE_CONTROLS = {
    "fps",
    "tickTimeUs",
    "tickTime",
    "uptime",
    "renderWait",
    "cpu",
    "freeHeap",
    "maxBlock",
    "rssi",
}
_PLATFORMS = ("number", "switch", "text", "select", "sensor", "binary_sensor")
# Configurations that write `Control.switch2` and read the echo.
_COMMAND_CONFIGS = ("default", "all pages+other")

_ENV_HOST, _ENV_SECONDS, _ENV_OUT, _ENV_CONFIGS = "MLHOST", "MLSECS", "MLOUT", "MLCONFIGS"


def _names(configs: str) -> list[str]:
    """The configuration names in a comma list, or all of them when the list is empty."""
    return [name for name in configs.split(",") if name] or list(CONFIGS)


# --------------------------------------------------------------------------------------------------------
# The pytest module. It runs only under `python scripts/live_harness.py`, which sets the environment.
# --------------------------------------------------------------------------------------------------------


@pytest.fixture
def expected_lingering_tasks() -> bool:
    """The integration's socket task outlives the test by design."""
    return True


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The integration's heartbeat timer outlives the test by design."""
    return True


def _health(doc: dict[str, Any]) -> dict[str, Any]:
    # Firmware from 7.1.0 names the byte fields with their unit, freeHeapBytes, and older firmware without.
    return {
        "fps": doc.get("fps"),
        "tickTimeUs": doc.get("tickTimeUs"),
        "freeHeap": doc.get("freeHeapBytes", doc.get("freeHeap")),
        "maxBlock": doc.get("maxBlockBytes", doc.get("maxBlock")),
    }


def _same(platform: str, expected: Any, state: str) -> bool:
    """Whether an entity state shows the value the device reports."""
    try:
        if platform in ("switch", "binary_sensor"):
            return state == ("on" if bool(expected) else "off")
        if platform in ("number", "sensor"):
            return abs(float(state) - float(expected)) < 1e-6
    except (TypeError, ValueError):
        pass
    return state == str(expected)


def _naming(hass, entry, coordinator) -> dict[str, Any]:
    """Every device name and entity id and friendly name starts with the instance name, once."""
    instance = coordinator.async_device_info(None)["name"]
    slug = slugify(instance)
    devices = dr.async_get(hass)
    problems: list[str] = []
    child_names: dict[str, str | None] = {}
    for root in nav_roots(coordinator.data.modules):
        if not coordinator.section_enabled(root.name):
            continue
        device = devices.async_get_child_device_by_identifier(
            (DOMAIN, f"{coordinator.mac}_{root.name}"), entry.entry_id
        )
        child_names[root.name] = device.name if device is not None else None
        if device is None or device.name != f"{instance} {root.name}":
            problems.append(
                f"device {root.name}: {child_names[root.name]!r}, expected {instance + ' ' + root.name!r}"
            )
    registry = er.async_get(hass)
    rows = er.async_entries_for_config_entry(registry, entry.entry_id)
    for row in rows:
        object_id = row.entity_id.split(".", 1)[1]
        if not object_id.startswith(f"{slug}_") or object_id.startswith(f"{slug}_{slug}_"):
            problems.append(f"entity id {row.entity_id}")
        state = hass.states.get(row.entity_id)
        friendly = state.attributes.get("friendly_name", "") if state is not None else None
        if friendly is not None and not friendly.startswith(f"{instance} "):
            problems.append(f"friendly name {friendly!r} on {row.entity_id}")
    light = registry.async_get_entity_id("light", DOMAIN, f"{coordinator.mac}_light")
    light_state = hass.states.get(light) if light else None
    return {
        "instance": instance,
        "child_devices": child_names,
        "light": light,
        "light_friendly_name": light_state.attributes.get("friendly_name")
        if light_state is not None
        else None,
        "rows": len(rows),
        "problems": problems[:12],
        "problem_count": len(problems),
    }


@pytest.mark.parametrize("name", _names(os.environ.get(_ENV_CONFIGS, "")))
async def test_config(hass, enable_custom_integrations, caplog, name: str) -> None:
    """One configuration against the device in `MLHOST`, appended to `MLOUT` as one JSON line."""
    host, port, tls = parse_address(os.environ[_ENV_HOST], None)
    seconds = float(os.environ.get(_ENV_SECONDS, "20"))
    out = os.environ[_ENV_OUT]
    base = f"{'https' if tls else 'http'}://{host_for_url(host)}:{port}"
    # The Home Assistant test plugin blocks sockets and DNS. This module is the exception.
    pytest_socket._remove_restrictions()
    socket.getaddrinfo = _real_getaddrinfo
    caplog.set_level(logging.INFO, logger="custom_components.moonlight")
    record: dict[str, Any] = {
        "host": host,
        "config": name,
        "options": CONFIGS[name],
        "observe_s": seconds,
    }

    async with aiohttp.ClientSession() as probe:

        async def get_json(path: str, timeout: float = 60) -> Any:
            async with probe.get(
                f"{base}{path}", timeout=aiohttp.ClientTimeout(total=timeout)
            ) as response:
                return await response.json(content_type=None)

        system = await get_json("/api/system")
        record["version"] = system.get("version")
        before = _health(system)

        requests: list[tuple[float, str, str, float, str]] = []
        t_start = time.perf_counter()
        original_request = MoonLightClient._async_request
        original_connected = MoonLightCoordinator._async_set_connected
        original_handle = MoonLightCoordinator._async_handle
        original_catalog = MoonLightCoordinator._async_load_catalog
        import custom_components.moonlight.coordinator as coordinator_module  # noqa: PLC0415

        original_session = coordinator_module.async_get_clientsession
        transitions: list[tuple[float, bool]] = []
        frames: Counter[str] = Counter()
        frame_bytes: Counter[str] = Counter()
        catalog_s: list[float] = []

        async def timed(self, method, path, body=None):
            t0 = time.perf_counter()
            status = "ok"
            try:
                return await original_request(self, method, path, body)
            except Exception as err:
                status = type(err).__name__
                raise
            finally:
                requests.append(
                    (
                        round(t0 - t_start, 2),
                        method,
                        path,
                        round(time.perf_counter() - t0, 3),
                        status,
                    )
                )

        def set_connected(self, connected):
            if self.data.connected != connected:
                transitions.append((round(time.perf_counter() - t_start, 2), connected))
            return original_connected(self, connected)

        async def handle(self, ws, message):
            data = getattr(message, "data", "")
            kind = "other"
            if isinstance(data, str):
                if data.startswith('{"modules"') or '"modules":[' in data[:40]:
                    kind = "doc"
                elif data.startswith('{"patch"'):
                    kind = "patch"
                frame_bytes[kind] += len(data)
            frames[kind] += 1
            return await original_handle(self, ws, message)

        async def catalog(self):
            t0 = time.perf_counter()
            try:
                return await original_catalog(self)
            finally:
                catalog_s.append(round(time.perf_counter() - t0, 2))

        MoonLightClient._async_request = timed
        MoonLightCoordinator._async_set_connected = set_connected
        MoonLightCoordinator._async_handle = handle
        MoonLightCoordinator._async_load_catalog = catalog
        coordinator_module.async_get_clientsession = lambda hass_: probe

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_HOST: host, CONF_PORT: port, CONF_TLS: tls},
            options=CONFIGS[name],
            unique_id=dr.format_mac(system["mac"]),
            title=f"live {name}",
        )
        entry.add_to_hass(hass)
        try:
            t0 = time.perf_counter()
            record["setup_ok"] = await hass.config_entries.async_setup(entry.entry_id)
            record["setup_s"] = round(time.perf_counter() - t0, 2)
            if not record["setup_ok"]:
                record["entry_state"] = str(entry.state)
                pytest.fail(f"{name}: the entry did not set up ({entry.state})")
            coordinator = entry.runtime_data
            registry = er.async_get(hass)

            samples: list[dict[str, Any]] = []
            t_obs = time.perf_counter()
            while time.perf_counter() - t_obs < seconds:
                await asyncio.sleep(5)
                try:
                    health = _health(await get_json("/api/system", 20))
                except Exception as err:
                    health = {"error": type(err).__name__}
                rows = er.async_entries_for_config_entry(registry, entry.entry_id)
                states = [hass.states.get(row.entity_id) for row in rows if not row.disabled_by]
                samples.append(
                    {
                        "t": round(time.perf_counter() - t_obs),
                        "connected": coordinator.connected,
                        "unavailable": sum(
                            1
                            for state in states
                            if state is not None and state.state == "unavailable"
                        ),
                        "entities": len(states),
                        **health,
                    }
                )
            flags = [sample["connected"] for sample in samples]
            fps = [s["fps"] for s in samples if isinstance(s.get("fps"), int | float)]
            heap = [s["freeHeap"] for s in samples if s.get("freeHeap")]
            by_path = Counter((method, path) for _, method, path, _, _ in requests)
            record |= {
                "samples": samples,
                "connected_transitions": transitions,
                "reconnects": sum(1 for _, up in transitions if up) - 1,
                "frames": dict(frames),
                "frame_bytes": dict(frame_bytes),
                "catalog_load_s": catalog_s,
                "connected_fraction": round(sum(flags) / len(flags), 2) if flags else None,
                "device_fps": {
                    "before": before.get("fps"),
                    "median": statistics.median(fps) if fps else None,
                    "min": min(fps) if fps else None,
                },
                "device_freeHeap": {
                    "before": before.get("freeHeap"),
                    "min": min(heap) if heap else None,
                    "last": heap[-1] if heap else None,
                },
                "http": {f"{method} {path}": n for (method, path), n in by_path.items()},
                "http_slow(t,method,path,s,status)": [r for r in requests if r[3] > 1.0][:10],
            }

            # Entities against a fresh REST read.
            controls = parse_tree(await get_json("/api/state"))[1]
            counts: Counter[str] = Counter()
            compared = mismatches = unavailable = unknown = missing = 0
            mismatch_rows: list[tuple[str, str, str, str]] = []
            for platform in _PLATFORMS:
                for control in coordinator.controls_for(platform):
                    unique_id = control_unique_id(coordinator.mac, control.module, control.name)
                    entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
                    counts[platform] += 1
                    state = hass.states.get(entity_id) if entity_id else None
                    if state is None:
                        missing += 1
                    elif state.state == "unavailable":
                        unavailable += 1
                    elif state.state == "unknown":
                        unknown += 1
                    else:
                        reference = controls.get((control.module, control.name))
                        if (
                            reference is None
                            or platform == "select"
                            or control.module in _VOLATILE_MODULES
                            or control.name.startswith("@")
                            or control.name in _VOLATILE_CONTROLS
                        ):
                            continue
                        compared += 1
                        if not _same(platform, reference.value, state.state):
                            mismatches += 1
                            mismatch_rows.append(
                                (
                                    f"{control.module}.{control.name}",
                                    platform,
                                    str(reference.value)[:30],
                                    state.state[:30],
                                )
                            )
            record["unavailable_entities"] = [
                row.entity_id
                for row in er.async_entries_for_config_entry(registry, entry.entry_id)
                if not row.disabled_by
                and (
                    hass.states.get(row.entity_id) is None
                    or hass.states.get(row.entity_id).state == "unavailable"
                )
            ][:14]
            record["entities"] = {
                "expected_by_platform": dict(counts),
                "registered": len(er.async_entries_for_config_entry(registry, entry.entry_id)),
                "missing_state": missing,
                "unavailable": unavailable,
                "unknown": unknown,
                "compared": compared,
                "mismatches": mismatches,
                "mismatch_rows": mismatch_rows[:12],
            }
            record["devices"] = len(
                dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
            )
            record["naming"] = _naming(hass, entry, coordinator)

            if name in _COMMAND_CONFIGS:
                record["command"] = await _command(hass, probe, base, coordinator, registry)

            assert not record["naming"]["problems"], record["naming"]["problems"]
        finally:
            if entry.state.value == "loaded":
                await hass.config_entries.async_unload(entry.entry_id)
            MoonLightClient._async_request = original_request
            MoonLightCoordinator._async_set_connected = original_connected
            MoonLightCoordinator._async_handle = original_handle
            MoonLightCoordinator._async_load_catalog = original_catalog
            coordinator_module.async_get_clientsession = original_session
            record["log"] = dict(
                Counter(
                    f"{r.levelname}: {r.getMessage()[:160]}"
                    for r in caplog.records
                    if r.name.startswith("custom_components.moonlight")
                    and r.levelno >= logging.INFO
                ).most_common(12)
            )
            try:
                record["device_after"] = _health(await get_json("/api/system", 30))
            except Exception as err:
                record["device_after"] = {"error": type(err).__name__}
            with open(out, "a", encoding="utf-8") as handle_out:
                handle_out.write(json.dumps(record, default=str) + "\n")


async def _command(hass, probe, base: str, coordinator, registry) -> dict[str, Any]:
    """Turn `Control.switch2` over and back, timing the service call and the state echo."""
    unique_id = control_unique_id(coordinator.mac, "Control", "switch2")
    entity_id = registry.async_get_entity_id("switch", DOMAIN, unique_id)
    if not entity_id:
        return {"skipped": "no Control.switch2 switch entity"}
    if not coordinator.connected:
        return {"skipped": "socket not connected"}
    if hass.states.get(entity_id).state == "unavailable":
        return {
            "skipped": "Control.switch2 is unavailable: its desk slot has no target on this device"
        }
    start_on = hass.states.get(entity_id).state == "on"
    trials = []
    for target in (not start_on, start_on):
        t0 = time.perf_counter()
        await hass.services.async_call(
            "switch", "turn_on" if target else "turn_off", {"entity_id": entity_id}, blocking=True
        )
        called = time.perf_counter() - t0
        confirmed = None
        while time.perf_counter() - t0 < 8:
            if (hass.states.get(entity_id).state == "on") == target:
                confirmed = time.perf_counter() - t0
                break
            await asyncio.sleep(0.02)
        trials.append(
            {
                "to": target,
                "call_s": round(called, 3),
                "state_s": round(confirmed, 3) if confirmed else None,
            }
        )
    async with probe.get(f"{base}/api/state", timeout=aiohttp.ClientTimeout(total=60)) as response:
        after = parse_tree(await response.json(content_type=None))[1][("Control", "switch2")].value
    return {
        "entity": entity_id,
        "trials": trials,
        "device_value_after": after,
        "restored": bool(after) == start_on,
    }


# --------------------------------------------------------------------------------------------------------
# The command line: one pytest run per host, then a summary.
# --------------------------------------------------------------------------------------------------------


def _summarise(path: Path) -> list[str]:
    """One block per configuration in a host's results, headed by the instance and its light."""
    records = [json.loads(raw) for raw in path.read_text(encoding="utf-8").splitlines()]
    lines: list[str] = []
    named = next((r["naming"] for r in records if r.get("naming")), None)
    if named:
        lines.append(
            f"  instance {named['instance']!r}  light {named['light']}  ({named['light_friendly_name']})"
        )
    for record in records:
        if not record.get("setup_ok"):
            lines.append(f"  {record['config']:26} SETUP FAILED {record.get('entry_state', '')}")
            continue
        entities, naming = record["entities"], record["naming"]
        fps, heap = record["device_fps"], record["device_freeHeap"]
        command = record.get("command") or {}
        trials = command.get("trials") or []
        confirmed = [t["state_s"] for t in trials]
        echo = max(confirmed) if confirmed and None not in confirmed else None
        lines.append(
            f"  {record['config']:26} setup {record['setup_s']:>5}s  connected {record['connected_fraction']}  "
            f"reconnects {record['reconnects']}  entities {entities['registered']:>3}  "
            f"unavailable {entities['unavailable']:>2}  mismatches {entities['mismatches']}/{entities['compared']}  "
            f"fps {fps['median']}(min {fps['min']})  heap min {heap['min']}  "
            f"naming problems {naming['problem_count']}"
            + (f"  echo {echo}s" if echo is not None else "")
            + (f"  command skipped ({command['skipped']})" if "skipped" in command else "")
        )
        for problem in naming["problems"][:3]:
            lines.append(f"      naming: {problem}")
        for row in entities["mismatch_rows"][:3]:
            lines.append(f"      mismatch: {row}")
        warnings = {k: v for k, v in record["log"].items() if k.startswith(("WARNING", "ERROR"))}
        for message, count in warnings.items():
            lines.append(f"      log: {count}x {message}")
    return lines


def main(argv: list[str] | None = None) -> int:
    """Run the harness against each host in turn and print what it found."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("hosts", nargs="+", help="a device host, with an optional port or scheme")
    parser.add_argument(
        "--seconds", type=float, default=20, help="observation time per configuration"
    )
    parser.add_argument("--configs", default="", help=f"comma list from: {', '.join(CONFIGS)}")
    parser.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "moonlight-live")
    args = parser.parse_args(argv)
    unknown = [name for name in args.configs.split(",") if name and name not in CONFIGS]
    if unknown:
        parser.error(f"unknown configuration {unknown}; choose from {list(CONFIGS)}")
    args.out.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent.parent
    status = 0
    for host in args.hosts:
        label = "".join(c if c.isalnum() or c in ".-" else "_" for c in host)
        results, log = args.out / f"{label}.jsonl", args.out / f"{label}.log"
        results.unlink(missing_ok=True)
        env = {
            **os.environ,
            "PYTHONPATH": str(root),
            _ENV_HOST: host,
            _ENV_SECONDS: str(args.seconds),
            _ENV_OUT: str(results),
            _ENV_CONFIGS: args.configs,
        }
        print(
            f"== {host}: {len(_names(args.configs))} configuration(s), {args.seconds:g}s each",
            flush=True,
        )
        with open(log, "w", encoding="utf-8") as sink:
            code = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-c",
                    "/dev/null",
                    "--rootdir",
                    str(Path(__file__).parent),
                    "--asyncio-mode=auto",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    str(Path(__file__).resolve()),
                ],  # fmt: skip
                env=env,
                stdout=sink,
                stderr=subprocess.STDOUT,
                cwd=root,
                check=False,
            ).returncode
        if results.exists():
            print("\n".join(_summarise(results)))
        print(f"  pytest exit {code}  results {results}  log {log}\n", flush=True)
        status = status or code
    return status


if __name__ == "__main__":
    raise SystemExit(main())

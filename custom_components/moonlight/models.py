"""The module tree, as Home Assistant needs it.

The wire format is MoonLight's `GET /api/state` document and the `/ws` patch list.
Parsing accepts a newer firmware: an unknown control type is skipped, a missing field
uses a default, and a malformed node is dropped rather than failing the whole tree.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from awesomeversion import AwesomeVersion

from .const import (
    CONF_LITE_MODE,
    CONF_SHOW_DRIVERS,
    CONF_SHOW_OTHER,
    LIGHT_CONTROLS,
    LITE_AUTO,
    LITE_EXCLUDED_PAGES,
    LITE_ON,
    NAV_GROUPS,
    NUMBER_TYPES,
    PATH_MARK,
    PRESET_CONTROL,
    PRESET_MODULE,
    SECTION_OPTIONS,
    SENSOR_TYPES,
    SKIP_TYPES,
    SOCKET_COMMANDS_VERSION,
    SUBSCRIPTION_NAMES,
    TEXT_TYPES,
)
from .exceptions import MoonLightResponseError

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SLOT = re.compile(r"^(switch|encoder|fader)(\d+)$")
IPV4_ADDRESS = re.compile(
    r"^(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)$"
)

# confirm is the firmware's own "this cannot be undone". The names cover a build that omits the flag.
_DESTRUCTIVE_NAMES = frozenset({"factory reset", "format"})


def humanise(name: str) -> str:
    """Turn a control name such as `multiplyX` into `Multiply X`."""
    if name.startswith("@") and len(name) > 1:
        name = name[1:]
    slot = _SLOT.fullmatch(name)
    if slot:
        return f"{slot.group(1).capitalize()} {slot.group(2)}"
    spaced = _CAMEL.sub(" ", name).replace("_", " ").strip()
    if not spaced:
        return name
    return spaced[0].upper() + spaced[1:]


@dataclass(slots=True)
class Control:
    """One control on one module. `value` changes in place as patches arrive."""

    module: str
    name: str
    type: str
    value: Any = None
    minimum: int | None = None
    maximum: int | None = None
    options: tuple[str, ...] = ()
    readonly: bool = False
    hidden: bool = False
    min_mode: int = 0
    unit: str | None = None
    total: int | None = None
    number_field: bool = False
    confirm: bool = False
    synthetic: bool = False
    ordinal: int = 0
    target: str | None = None
    fader: bool = False
    encoder: bool = False
    switch_row: bool = False

    @property
    def surface(self) -> bool:
        """A desk slot: a switch, an encoder or a fader."""
        return self.fader or self.encoder or self.switch_row

    @property
    def assigned(self) -> bool:
        """A desk slot with nothing to drive is not a control yet. Anything else is."""
        return not self.surface or bool(self.target)

    @property
    def value_is_index(self) -> bool:
        """A select or palette stores an index unless the device sent the option's name.

        A missing value has not sent a name, so the next write is an index.
        """
        if self.type not in {"select", "palette"}:
            return False
        if isinstance(self.value, str | bool):
            return False
        return isinstance(self.value, int) or self.value is None

    @property
    def key(self) -> tuple[str, str]:
        """Module name and control name. Module names are unique across the tree."""
        return (self.module, self.name)


@dataclass(slots=True)
class Module:
    """One node of the module tree."""

    name: str
    type: str
    role: str
    enabled: bool
    respects_enabled: bool
    status: str | None = None
    severity: str | None = None
    parent: str | None = None
    ordinal: int = 0


@dataclass(frozen=True, slots=True)
class Look:
    """One effect preset. Applying it does not rewire pins or geometry.

    `row` is the id current firmware applies. `slot` is the 1-based pad on the Control
    grid, or the 1-based place in the preset list before grid slots existed. `ps` is the
    1-based place in the preset list, which older firmware applies with `{"ps": ps}`.
    """

    name: str
    row: str
    active: bool
    slot: int = 0
    ps: int = 0


@dataclass(slots=True)
class MoonLightData:
    """Everything the entities read. Patches mutate this object; they do not replace it."""

    system: dict[str, Any]
    modules: dict[str, Module]
    controls: dict[tuple[str, str], Control]
    looks: tuple[Look, ...]
    connected: bool = False
    last_error: str | None = None
    unknown_types: set[str] = field(default_factory=set)


def entity_platform(control: Control) -> str | None:
    """The Home Assistant platform for this control, or None when it is not an entity."""
    if control.hidden or control.key in LIGHT_CONTROLS or control.type in SKIP_TYPES:
        return None
    if control.type == "bool":
        return "binary_sensor" if control.readonly else "switch"
    if control.type in NUMBER_TYPES:
        return "sensor" if control.readonly else "number"
    if control.type in {"select", "palette"}:
        return "sensor" if control.readonly else "select"
    if control.type in TEXT_TYPES:
        return "sensor" if control.readonly else "text"
    if control.type == "button":
        return None if control.readonly else "button"
    if control.type in SENSOR_TYPES:
        return "sensor"
    return None


def _module_covered(
    modules: dict[str, Module], name: str, covered: set[str], only: set[str]
) -> bool:
    """Whether the subscription named `name` with its descendants, or `name` alone."""
    if "*" in covered:
        return True
    current = modules.get(name)
    seen: set[str] = set()
    first = True
    while current is not None and current.name not in seen:
        if current.name in covered or (first and current.name in only):
            return True
        seen.add(current.name)
        first = False
        current = modules.get(current.parent) if current.parent is not None else None
    return False


def merge_uncovered(
    previous_modules: dict[str, Module],
    previous_controls: dict[tuple[str, str], Control],
    modules: dict[str, Module],
    controls: dict[tuple[str, str], Control],
    covered: set[str],
    only: set[str] = frozenset(),
) -> None:
    """Keep modules and controls the subscription did not cover.

    A socket document sends subscribed trees whole, `only` modules without their
    children's controls, and every other tree either omitted or as a control-free
    outline. Replacing the tree blindly would drop pages the entry has not turned on yet.
    """
    present_roots = {module.name for module in modules.values() if module.parent is None}
    incoming_modules = set(modules)
    for name, module in previous_modules.items():
        if name in modules:
            continue
        root = root_module(previous_modules, name)
        if (
            root is None
            or root.name in present_roots
            or _module_covered(previous_modules, name, covered, only)
        ):
            continue
        modules[name] = module
    for key, control in previous_controls.items():
        current_module = modules.get(control.module)
        if current_module is None or _module_covered(
            previous_modules, control.module, covered, only
        ):
            continue
        if (
            control.module in incoming_modules
            and control.name == "@status"
            and current_module.status is None
        ):
            continue
        if key in controls:
            existing = controls[key]
            if control.name == "enabled" and not control.synthetic and existing.synthetic:
                controls[key] = Control(
                    module=control.module,
                    name=control.name,
                    type=control.type,
                    value=existing.value,
                    readonly=control.readonly,
                    hidden=control.hidden,
                    min_mode=control.min_mode,
                    minimum=control.minimum,
                    maximum=control.maximum,
                    unit=control.unit,
                    total=control.total,
                    options=control.options,
                    number_field=control.number_field,
                    confirm=control.confirm,
                    ordinal=control.ordinal,
                    target=control.target,
                    fader=control.fader,
                    encoder=control.encoder,
                    switch_row=control.switch_row,
                )
            continue
        controls[key] = control


def root_module(modules: dict[str, Module], name: str) -> Module | None:
    """The side-nav entry that contains this module. Child cards live on that device."""
    current = modules.get(name)
    seen: set[str] = set()
    while current is not None and current.parent is not None and current.name not in seen:
        seen.add(current.name)
        parent = modules.get(current.parent)
        if parent is None:
            break
        current = parent
    return current


def card_path(modules: dict[str, Module], name: str) -> tuple[str, ...]:
    """The nested cards above this module, not including the side-nav root.

    On the Effects page, Pulse's path is ``("Layer", "Pulse")``.
    """
    chain: list[str] = []
    current = modules.get(name)
    seen: set[str] = set()
    while current is not None and current.parent is not None and current.name not in seen:
        seen.add(current.name)
        chain.append(current.name)
        current = modules.get(current.parent)
    chain.reverse()
    return tuple(chain)


def _target_label(modules: dict[str, Module], target: str) -> str | None:
    """`Module.control` as the control's label.

    `enabled` is named by the module. A control on a nested card carries that card's name,
    so two slots that drive different layers read differently.
    """
    module, dot, name = target.partition(".")
    if not dot or not name:
        return None
    if name == "enabled":
        return humanise(module)
    owner = modules.get(module)
    if owner is not None and owner.parent is not None:
        return f"{humanise(module)} {humanise(name)}"
    return humanise(name)


# Home Assistant lists a device's entities by name, with numeric collation. The leading
# number is the Control card's bank, so the device page keeps the order that card draws:
# switches, encoders, faders, then the preset pads.
_DESK = (
    ("switch_row", "1 Switch"),
    ("encoder", "2 Encoder"),
    ("fader", "3 Fader"),
)
_PRESET = "4 Preset"


def _desk_head(control: Control) -> str | None:
    """`2 Encoder 4` for a desk slot, or None for an ordinary control."""
    if not control.surface:
        return None
    for flag, head in _DESK:
        if getattr(control, flag):
            slot = _SLOT.fullmatch(control.name)
            number = slot.group(2) if slot else ""
            return f"{head} {number}".strip()
    return None


def entity_name(modules: dict[str, Module], control: Control) -> str:
    """The control's label, preceded by the nested cards it sits on.

    A desk slot is named by its bank, its channel and what it drives. The bank
    changes the name when the desk reassigns the slot. An empty slot keeps the
    bank and the channel.
    """
    driven = _target_label(modules, control.target) if control.target else None
    head = _desk_head(control)
    if head is not None:
        label = f"{head}{PATH_MARK}{driven}" if driven else head
    else:
        label = driven or humanise(control.name)
    path = card_path(modules, control.module)
    if not path:
        return label
    return PATH_MARK.join((*path, label))


def preset_name(slot: int, name: str | None = None) -> str:
    """The pad's place in the preset list, then the name written on the pad."""
    head = f"{_PRESET} {slot}"
    return f"{head}{PATH_MARK}{name}" if name else head


def nav_sort_key(module: Module) -> tuple[int, int, int]:
    """Side-nav order. A root the nav does not name sorts after the named groups."""
    for group_index, group in enumerate(NAV_GROUPS):
        if module.name in group:
            return (group_index, group.index(module.name), module.ordinal)
    return (len(NAV_GROUPS), module.ordinal, 0)


def control_order(modules: dict[str, Module], control: Control) -> tuple[int, ...]:
    """Document order inside a module, and side-nav order between modules.

    The Control card declares display, switches, encoders, then faders. That declaration
    order is the order the web interface renders.
    """
    root = root_module(modules, control.module)
    group = nav_sort_key(root) if root is not None else (len(NAV_GROUPS), 0, 0)
    module = modules.get(control.module)
    module_ordinal = module.ordinal if module is not None else 0
    return (*group, module_ordinal, control.ordinal)


def nav_roots(modules: dict[str, Module]) -> list[Module]:
    """Root modules in side-nav order. A root the nav does not name follows, in tree order."""
    roots = [module for module in modules.values() if module.parent is None]
    return sorted(roots, key=nav_sort_key)


def is_lite(options: Mapping[str, Any], system: Mapping[str, Any]) -> bool:
    """True when Lite mode applies: the option says on, or says auto and the device reports internal RAM.

    A computer or a container reports 0 for `freeInternalBytes` and `freeHeapBytes`. A board reports its free bytes.
    Firmware before 7.1.0 names them `freeInternal` and `freeHeap`.
    """
    mode = options.get(CONF_LITE_MODE, LITE_AUTO)
    if mode != LITE_AUTO:
        return mode == LITE_ON
    return any(
        isinstance(value, int) and not isinstance(value, bool) and value > 0
        for value in (
            system.get("freeInternalBytes", system.get("freeInternal")),
            system.get("freeHeapBytes", system.get("freeHeap")),
        )
    )


def page_allowed(name: str, lite: bool) -> bool:
    """Lite mode leaves out the pages whose list controls outgrow the board's socket backlog."""
    return not (lite and name in LITE_EXCLUDED_PAGES)


def requested_frame(
    options: Mapping[str, Any], root_names: Sequence[str] = (), *, lite: bool = False
) -> dict[str, list[str]]:
    """The names the options ask for, before the firmware's eight-name limit applies.

    Control is named with its children. Drivers is named alone, so the light can
    read the palette without the driver cards, and with its children when that
    page is on. Each other page that is on is named with its children. A root the
    nav does not list is named when Other modules is on. Control and Drivers come first.
    """
    with_children = ["Control"]
    if options.get(CONF_SHOW_DRIVERS) is True:
        with_children.append("Drivers")
    for name in (page for group in NAV_GROUPS for page in group):
        if name in ("Control", "Drivers"):
            continue
        key = SECTION_OPTIONS.get(name)
        if key is not None and options.get(key) is True and page_allowed(name, lite):
            with_children.append(name)
    if options.get(CONF_SHOW_OTHER) is True:
        named = set(with_children)
        for name in root_names:
            if name and name not in named and name not in SECTION_OPTIONS:
                with_children.append(name)
                named.add(name)
    frame: dict[str, list[str]] = {"subscribe": with_children}
    if options.get(CONF_SHOW_DRIVERS) is not True:
        frame["only"] = ["Drivers"]
    return frame


def frame_names(frame: Mapping[str, Sequence[str]]) -> int:
    """How many names the firmware must keep for this frame: `subscribe`, then `only`."""
    return len(frame["subscribe"]) + len(frame.get("only", ()))


def subscription_frame(
    options: Mapping[str, Any], root_names: Sequence[str] = (), *, lite: bool = False
) -> dict[str, list[str]]:
    """The `/ws` frame for the pages this entry shows.

    The firmware keeps eight names. A device with room for the whole tree is sent `*`
    when the options need more. A Lite device keeps the first eight, and the options
    form refuses to save a selection that needs more.
    """
    frame = requested_frame(options, root_names, lite=lite)
    if frame_names(frame) <= SUBSCRIPTION_NAMES:
        return frame
    if not lite:
        return {"subscribe": ["*"]}
    only = frame.get("only", [])
    kept: dict[str, list[str]] = {"subscribe": frame["subscribe"][: SUBSCRIPTION_NAMES - len(only)]}
    if only:
        kept["only"] = only
    return kept


def is_destructive(control: Control) -> bool:
    """Factory reset and a filesystem format. The web UI asks for a second press."""
    return control.confirm or control.name in _DESTRUCTIVE_NAMES


def uses_socket_commands(version: object) -> bool:
    """True from the v7.0.0 release up. Older firmware and a 7.0.0-dev build stay on HTTP."""
    if not isinstance(version, str) or not version:
        return False
    parsed = AwesomeVersion(version)
    if not parsed.valid:
        return False
    return parsed >= AwesomeVersion(SOCKET_COMMANDS_VERSION)


def coerce_value(control: Control, value: Any) -> Any:
    """Shape a value the way the control's type stores it.

    A numeric control is an integer, so a float is truncated before the range check.
    A select that stores an index accepts the option's name.
    """
    if control.type in NUMBER_TYPES and isinstance(value, float) and math.isfinite(value):
        return int(value)
    if (
        control.type in {"select", "palette"}
        and control.value_is_index
        and isinstance(value, str)
        and value in control.options
    ):
        return control.options.index(value)
    return value


def rejection(control: Control, value: Any) -> str | None:
    """The device's refusal text when the value cannot be that control, else None.

    The phrases match `POST /api/control`, so a check made here and a check the device
    makes over HTTP read the same to the user.
    """
    if control.readonly or control.type in SENSOR_TYPES:
        return "control is read-only"
    if control.type == "bool":
        if not isinstance(value, bool):
            return "value malformed"
        return None
    if control.type in NUMBER_TYPES:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return "value malformed"
        if isinstance(value, float) and not math.isfinite(value):
            return "value malformed"
        number = int(value)
        if control.minimum is not None and number < control.minimum:
            return "value out of range"
        if control.maximum is not None and number > control.maximum:
            return "value out of range"
        return None
    if control.type in {"select", "palette"}:
        if control.value_is_index:
            if isinstance(value, int) and not isinstance(value, bool):
                if value < 0 or (control.options and value >= len(control.options)):
                    return "value out of range"
                return None
            return "value malformed"
        if not isinstance(value, str):
            return "value malformed"
        if control.options and value not in control.options:
            return "value out of range"
        return None
    if control.type in TEXT_TYPES:
        if not isinstance(value, str):
            return "value malformed"
        if control.type == "ipv4" and IPV4_ADDRESS.match(value) is None:
            return "value malformed"
        return None
    return None


def option_names(raw: Any) -> tuple[str, ...]:
    """Names from a select's string list or a palette's `{name, colors}` objects."""
    if not isinstance(raw, list):
        return ()
    names: list[str] = []
    for item in raw:
        if isinstance(item, str) and item:
            names.append(item)
        elif isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return tuple(names)


def _optional_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return int(raw)


def parse_control(module: str, raw: Any, ordinal: int = 0) -> Control | None:
    """One control object from the state document, or None when it has no name and type."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    ctype = raw.get("type")
    if not isinstance(name, str) or not name or not isinstance(ctype, str) or not ctype:
        return None
    target = raw.get("target")
    return Control(
        module=module,
        name=name,
        type=ctype,
        value=raw.get("value"),
        minimum=_optional_int(raw.get("min")),
        maximum=_optional_int(raw.get("max")),
        options=option_names(raw.get("options")),
        readonly=raw.get("readonly") is True,
        hidden=raw.get("hidden") is True,
        min_mode=_optional_int(raw.get("minMode")) or 0,
        unit=raw.get("unit") if isinstance(raw.get("unit"), str) and raw.get("unit") else None,
        total=_optional_int(raw.get("total")),
        number_field=raw.get("numberField") is True,
        confirm=raw.get("confirm") is True,
        ordinal=ordinal,
        target=target if isinstance(target, str) and target else None,
        fader=raw.get("fader") is True,
        encoder=raw.get("encoder") is True,
        switch_row=raw.get("switchRow") is True,
    )


def parse_looks(value: Any) -> tuple[Look, ...]:
    """Effect looks from the `presets` list. Any other role is left out.

    A Drivers or Layouts preset rewires pins or geometry. Only a row whose single role
    is `effects` is a look.
    """
    if not isinstance(value, list):
        return ()
    looks: list[Look] = []
    for index, row in enumerate(value):
        if not isinstance(row, dict):
            continue
        roles = row.get("roles")
        if not isinstance(roles, list):
            roles = row.get("activeRoles")
        if roles != ["effects"]:
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        row_id = row.get("id", name)
        if isinstance(row_id, bool) or not isinstance(row_id, int | str):
            continue
        raw_slot = _optional_int(row.get("slot"))
        pad = raw_slot + 1 if raw_slot is not None and raw_slot >= 0 else index + 1
        looks.append(
            Look(
                name=name,
                row=str(row_id),
                active=row.get("active") is True,
                slot=pad,
                ps=index + 1,
            )
        )
    return tuple(looks)


_KNOWN_TYPES = (
    SKIP_TYPES | SENSOR_TYPES | NUMBER_TYPES | TEXT_TYPES | {"bool", "button", "select", "palette"}
)


def _walk(
    node: Any,
    parent: str | None,
    ordinal: int,
    modules: dict[str, Module],
    controls: dict[tuple[str, str], Control],
    unknown: set[str],
) -> None:
    if not isinstance(node, dict):
        return
    name = node.get("name")
    if not isinstance(name, str) or not name or name in modules:
        for index, child in enumerate(node.get("children") or []):
            _walk(child, parent, index, modules, controls, unknown)
        return
    role = node.get("role") if isinstance(node.get("role"), str) else "generic"
    respects = node.get("respectsEnabled") is not False
    status = node.get("status") if isinstance(node.get("status"), str) else None
    severity = node.get("severity") if isinstance(node.get("severity"), str) else None
    modules[name] = Module(
        name=name,
        type=node.get("type") if isinstance(node.get("type"), str) else name,
        role=role,
        enabled=node.get("enabled") is not False,
        respects_enabled=respects,
        status=status,
        severity=severity,
        parent=parent,
        ordinal=ordinal,
    )
    raw_controls = node.get("controls")
    if isinstance(raw_controls, list):
        for index, item in enumerate(raw_controls):
            control = parse_control(name, item, index)
            if control is None:
                continue
            if (
                control.type not in _KNOWN_TYPES
                and not control.hidden
                and control.key not in LIGHT_CONTROLS
            ):
                unknown.add(control.type)
            controls[control.key] = control
    if respects and (name, "enabled") not in controls:
        controls[(name, "enabled")] = Control(
            module=name,
            name="enabled",
            type="bool",
            value=node.get("enabled") is not False,
            synthetic=True,
            ordinal=10_000,
        )
    if status is not None:
        controls[(name, "@status")] = Control(
            module=name,
            name="@status",
            type="display",
            value=status,
            readonly=True,
            ordinal=10_001,
        )
    for index, child in enumerate(node.get("children") or []):
        _walk(child, name, index, modules, controls, unknown)


def parse_tree(payload: Any) -> tuple[dict[str, Module], dict[tuple[str, str], Control], tuple[Look, ...], set[str]] | None:
    """Parse a full state document. None when `modules` is missing or empty."""
    if not isinstance(payload, dict):
        return None
    raw_modules = payload.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        return None
    modules: dict[str, Module] = {}
    controls: dict[tuple[str, str], Control] = {}
    unknown: set[str] = set()
    for index, node in enumerate(raw_modules):
        _walk(node, None, index, modules, controls, unknown)
    if not modules:
        return None
    presets = controls.get((PRESET_MODULE, PRESET_CONTROL))
    looks = parse_looks(presets.value if presets is not None else None)
    return modules, controls, looks, unknown


def _control_text(controls: dict[tuple[str, str], Control], module: str, name: str) -> str | None:
    control = controls.get((module, name))
    if control is None or not isinstance(control.value, str) or not control.value:
        return None
    return control.value


def supplement_system(system: dict[str, Any] | None, state: Any) -> dict[str, Any]:
    """Fill mac, version and name from the tree when `/api/system` omits them.

    v6.0.0 and the v7.0.0 release put neither field in `/api/system`. `System.mac`
    and `Firmware.version` are on the tree in both.
    """
    merged = dict(system) if isinstance(system, dict) else {}
    parsed = parse_tree(state)
    if parsed is None:
        return merged
    _, controls, _, _ = parsed
    if not isinstance(merged.get("mac"), str) or not merged.get("mac"):
        mac = _control_text(controls, "System", "mac")
        if mac is not None:
            merged["mac"] = mac
    if not isinstance(merged.get("version"), str) or not merged.get("version"):
        version = _control_text(controls, "Firmware", "version") or _control_text(
            controls, "Firmware", "appVersion"
        )
        if version is not None:
            merged["version"] = version
    if not isinstance(merged.get("name"), str) or not merged.get("name"):
        name = _control_text(controls, "System", "deviceName")
        if name is not None:
            merged["name"] = name
    return merged


def require_mac(system: dict[str, Any]) -> dict[str, Any]:
    """The MAC identifies the device. Without one this host is not MoonLight."""
    mac = system.get("mac")
    if not isinstance(mac, str) or not mac:
        raise MoonLightResponseError(
            "MoonLight did not report a MAC in /api/system or on the System card. "
            "The host is not a MoonLight device, or the port is the web UI of something else."
        )
    return system


def mirror_enabled(data: MoonLightData, module: str, control: str, value: Any) -> None:
    """A module's `enabled` control is also the module's own flag. Keep the two equal."""
    if (
        control == "enabled"
        and isinstance(value, bool)
        and (found := data.modules.get(module)) is not None
    ):
        found.enabled = value


def apply_patch(data: MoonLightData, patch: Any) -> bool:
    """Apply one `/ws` patch list. Return True when the tree must be read again.

    A patch that names a module or a control the integration has not seen is a schema
    change. The device normally sends a full document for that. Asking again covers a
    patch that arrived first.
    """
    if not isinstance(patch, list):
        return True
    resync = False
    for entry in patch:
        if not isinstance(entry, dict):
            resync = True
            continue
        path = entry.get("path")
        if not isinstance(path, str) or "/" not in path:
            resync = True
            continue
        module_name, control_name = path.split("/", 1)
        module = data.modules.get(module_name)
        if module is None:
            resync = True
            continue
        value = entry.get("value")
        if control_name == "@status":
            module.status = value if isinstance(value, str) and value else None
            if module.status is None:
                data.controls.pop((module_name, "@status"), None)
            else:
                data.controls[(module_name, "@status")] = Control(
                    module=module_name,
                    name="@status",
                    type="display",
                    value=module.status,
                    readonly=True,
                    ordinal=10_001,
                )
            continue
        if control_name == "@severity":
            module.severity = value if isinstance(value, str) else None
            continue
        if control_name.startswith("@"):
            continue
        control = data.controls.get((module_name, control_name))
        if control is None:
            resync = True
            continue
        control.value = value
        mirror_enabled(data, module_name, control_name, value)
        if module_name == PRESET_MODULE and control_name == PRESET_CONTROL:
            data.looks = parse_looks(value)
    return resync

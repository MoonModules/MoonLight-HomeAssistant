"""The tree parser. No Home Assistant, so a mapping mistake fails here."""

import pytest
from custom_components.moonlight.const import MOONLIGHT_API_VERSION
from custom_components.moonlight.exceptions import MoonLightResponseError
from custom_components.moonlight.models import (
    Control,
    apply_patch,
    coerce_value,
    control_order,
    entity_name,
    entity_platform,
    is_destructive,
    merge_uncovered,
    nav_roots,
    parse_looks,
    parse_tree,
    preset_name,
    rejection,
    require_mac,
    supplement_system,
    uses_socket_commands,
)

from .conftest import state


def test_nav_order_is_the_web_ui_order() -> None:
    """Control, then the pipeline, then the device pages."""
    parsed = parse_tree(state())
    assert parsed is not None
    modules, _, _, _ = parsed
    assert [module.name for module in nav_roots(modules)] == [
        "Control",
        "Layouts",
        "Effects",
        "Drivers",
        "System",
    ]


def test_nested_card_name_includes_the_path() -> None:
    """Pulse's speed sits on the Effects device as Layer · Pulse · Speed."""
    parsed = parse_tree(state())
    assert parsed is not None
    modules, controls, _, _ = parsed
    speed = controls[("Pulse", "speed")]
    assert entity_name(modules, speed) == "Layer · Pulse · Speed"
    assert entity_platform(speed) == "number"


def test_the_light_owns_the_first_desk_channel() -> None:
    """switch1, fader1 and encoder1 are the light. The rest of the desk stays."""
    parsed = parse_tree(state())
    assert parsed is not None
    modules, controls, _, unknown = parsed
    assert entity_platform(controls[("Control", "switch1")]) is None
    assert entity_platform(controls[("Control", "fader1")]) is None
    assert entity_platform(controls[("Control", "encoder1")]) is None
    assert entity_platform(controls[("Drivers", "on")]) == "switch"
    assert entity_name(modules, controls[("Control", "fader2")]) == "3 Fader 2 · Pulse Speed"
    assert entity_name(modules, controls[("Control", "fader1")]) == "3 Fader 1 · Brightness"
    assert entity_name(modules, controls[("Control", "switch2")]) == "1 Switch 2"
    assert preset_name(1, "Rainbow") == "4 Preset 1 · Rainbow"
    assert controls[("Control", "switch2")].assigned is False
    ordered = [
        control.name
        for control in sorted(
            (control for control in controls.values() if control.module == "Control"),
            key=lambda control: control_order(modules, control),
        )
        if control.name in {"display", "switch1", "switch2", "encoder1", "encoder2", "fader1", "fader2"}
    ]
    assert ordered == ["display", "switch1", "switch2", "encoder1", "encoder2", "fader1", "fader2"]
    assert "future-widget" in unknown


def test_only_effect_presets_are_looks() -> None:
    """A driver preset is not a look."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, _, looks, _ = parsed
    assert [look.name for look in looks] == ["Rainbow"]
    assert looks[0].active is True
    assert looks[0].row == "1"
    assert looks[0].slot == 1


def test_password_and_list_are_not_entities() -> None:
    """A password is obfuscated on the wire. A list is edited on the device."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, controls, _, _ = parsed
    assert entity_platform(controls[("Pulse", "secret")]) is None
    assert entity_platform(controls[("Control", "presets")]) is None


def test_out_of_range_uses_the_device_phrase() -> None:
    """The sentence matches POST /api/control."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, controls, _, _ = parsed
    assert rejection(controls[("Pulse", "speed")], 0) == "value out of range"
    assert rejection(controls[("Pulse", "speed")], 40) is None


def test_system_without_respects_enabled_has_no_enabled_switch() -> None:
    """A module that ignores enabled does not grow a switch that would do nothing."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, controls, _, _ = parsed
    assert ("System", "enabled") not in controls
    assert ("Pulse", "enabled") in controls


def test_patch_updates_a_value_and_a_missing_control_asks_for_resync() -> None:
    """A known leaf is patched. An unknown leaf means the tree must be read again."""
    parsed = parse_tree(state())
    assert parsed is not None
    modules, controls, looks, unknown = parsed
    from custom_components.moonlight.models import MoonLightData

    data = MoonLightData(system={}, modules=modules, controls=controls, looks=looks, unknown_types=unknown)
    assert apply_patch(data, [{"path": "Pulse/speed", "value": 90}]) is False
    assert data.controls[("Pulse", "speed")].value == 90
    assert apply_patch(data, [{"path": "Pulse/nope", "value": 1}]) is True


def test_looks_ignore_a_malformed_list() -> None:
    """A preset value that is not a list is no looks, not an exception."""
    assert parse_looks({"name": "Rainbow"}) == ()


def test_socket_commands_start_at_the_7_release() -> None:
    """7.0.0-dev compares below the release that shipped socket commands."""
    assert uses_socket_commands("6.0.0") is False
    assert uses_socket_commands("7.0.0-dev.83") is False
    assert uses_socket_commands("7.0.0") is True
    assert uses_socket_commands(MOONLIGHT_API_VERSION) is True
    assert uses_socket_commands(None) is False
    assert uses_socket_commands("local") is False


def test_a_float_is_truncated_before_the_range_check() -> None:
    """The range check sees the integer that will be sent."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, controls, _, _ = parsed
    speed = controls[("Pulse", "speed")]
    assert coerce_value(speed, 10.9) == 10
    assert rejection(speed, coerce_value(speed, 0.9)) == "value out of range"


def test_a_missing_select_value_writes_an_index() -> None:
    """No stored name means the control holds an index."""
    parsed = parse_tree(state())
    assert parsed is not None
    _, controls, _, _ = parsed
    waveform = controls[("Pulse", "waveform")]
    waveform.value = None
    assert waveform.value_is_index is True
    assert controls[("Drivers", "palette")].value_is_index is False


def test_a_document_keeps_a_page_the_subscription_did_not_name() -> None:
    """Effects stays when the socket was only asked for Control and Drivers."""
    parsed = parse_tree(state())
    assert parsed is not None
    previous_modules, previous_controls, _, _ = parsed
    named = {"modules": [module for module in state()["modules"] if module["name"] in {"Control", "Drivers"}]}
    parsed_named = parse_tree(named)
    assert parsed_named is not None
    modules, controls, _, _ = parsed_named
    merge_uncovered(previous_modules, previous_controls, modules, controls, {"Control", "Drivers"})
    assert "Effects" in modules
    assert "Layer" in modules
    assert ("Pulse", "speed") in controls
    control_only = {"modules": [module for module in state()["modules"] if module["name"] == "Control"]}
    parsed_covered = parse_tree(control_only)
    assert parsed_covered is not None
    covered, covered_controls, _, _ = parsed_covered
    merge_uncovered(previous_modules, previous_controls, covered, covered_controls, {"Control", "Effects"})
    assert "Effects" not in covered
    assert "Control" in covered


def test_factory_reset_and_format_are_destructive() -> None:
    """Those two presses wipe the device or the card. Identify does not."""
    assert is_destructive(Control("System", "factory reset", "button", confirm=True))
    assert is_destructive(Control("SdCard", "format", "button"))
    assert not is_destructive(Control("Pulse", "identify", "button"))


def test_the_tree_supplies_identity_when_system_omits_it() -> None:
    """v6 and the v7.0.0 release keep the MAC and the version on the cards."""
    body = state()
    for module in body["modules"]:
        if module["name"] == "System":
            module["controls"].append({"name": "mac", "type": "text", "value": "aa:bb:cc:dd:ee:ff", "readonly": True})
            module["controls"].append({"name": "deviceName", "type": "text", "value": "Board"})
    body["modules"].append(
        {
            "name": "Firmware",
            "type": "FirmwareUpdateModule",
            "controls": [{"name": "version", "type": "text", "value": "6.0.0", "readonly": True}],
        }
    )
    merged = supplement_system({"fps": 40}, body)
    assert merged["mac"] == "aa:bb:cc:dd:ee:ff"
    assert merged["version"] == "6.0.0"
    assert merged["name"] == "Board"
    with pytest.raises(MoonLightResponseError):
        require_mac(supplement_system({"ok": True}, {"ok": True}))

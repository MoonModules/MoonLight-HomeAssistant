"""The socket names the pages the entry shows, not the whole tree."""

from custom_components.moonlight.const import SUBSCRIPTION_NAMES
from custom_components.moonlight.models import (
    frame_names,
    is_lite,
    requested_frame,
    subscription_frame,
)

EVERY_PAGE = {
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


def test_default_names_control_and_drivers_alone() -> None:
    """Control with its children, and Drivers' own controls for the light's palette."""
    assert subscription_frame({}) == {"subscribe": ["Control"], "only": ["Drivers"]}


def test_a_shown_page_is_named_with_its_children() -> None:
    """Drivers joins the subscribe list once its page is on, in side-nav order after Control."""
    frame = subscription_frame(
        {"show_layouts": True, "show_effects": True, "show_drivers": True, "show_system": True}
    )
    assert frame == {"subscribe": ["Control", "Drivers", "Layouts", "Effects", "System"]}


def test_other_modules_are_named_after_the_pages() -> None:
    """A root the nav does not list is subscribed when Other modules is on."""
    frame = subscription_frame({"show_other": True}, ["MoonCloud", "Control", "Layouts"])
    assert frame["subscribe"] == ["Control", "MoonCloud"]
    assert frame["only"] == ["Drivers"]


def test_every_page_on_asks_for_the_whole_tree() -> None:
    """Control plus every page is more than the eight names the firmware keeps, so a device with room is sent `*`."""
    assert frame_names(requested_frame(EVERY_PAGE)) > SUBSCRIPTION_NAMES
    assert subscription_frame(EVERY_PAGE) == {"subscribe": ["*"]}


def test_a_page_set_within_eight_names_is_not_widened() -> None:
    """Eight names is what the firmware keeps, so those are sent by name."""
    options = {**EVERY_PAGE, "show_files": False, "show_devices": False}
    frame = subscription_frame(options)
    assert frame_names(frame) == SUBSCRIPTION_NAMES
    assert "*" not in frame["subscribe"]


def test_lite_leaves_out_the_pages_with_large_lists() -> None:
    """System and Devices carry the lists the firmware re-sends whole every second."""
    frame = subscription_frame(EVERY_PAGE, lite=True)
    assert "System" not in frame["subscribe"]
    assert "Devices" not in frame["subscribe"]
    assert frame["subscribe"] == [
        "Control",
        "Drivers",
        "Layouts",
        "Effects",
        "File Manager",
        "Network",
        "Services",
        "Firmware",
    ]


def test_lite_keeps_eight_names_and_the_palette() -> None:
    """A Lite selection past eight is cut there, with Drivers still named alone for the light's palette."""
    options = {**EVERY_PAGE, "show_drivers": False, "show_other": True}
    frame = subscription_frame(options, ["MoonCloud", "Extra"], lite=True)
    assert frame_names(frame) == SUBSCRIPTION_NAMES
    assert frame["only"] == ["Drivers"]
    assert frame["subscribe"][0] == "Control"


def test_lite_is_read_from_the_device_unless_the_option_says() -> None:
    """A board reports internal RAM. A computer or a container reports none."""
    board = {"freeInternal": 95192, "freeHeap": 95192}
    computer = {"freeInternal": 0, "freeHeap": 0}
    assert is_lite({}, board) is True
    assert is_lite({"lite_mode": "auto"}, board) is True
    assert is_lite({}, computer) is False
    assert is_lite({}, {}) is False
    assert is_lite({"lite_mode": "off"}, board) is False
    assert is_lite({"lite_mode": "on"}, computer) is True
    assert is_lite({}, {"freeHeap": 80000}) is True
    # Firmware from 7.1.0 names the fields with their unit.
    assert is_lite({}, {"freeInternalBytes": 95192, "freeHeapBytes": 95192}) is True
    assert is_lite({}, {"freeInternalBytes": 0, "freeHeapBytes": 0}) is False

"""Buttons: a MoonLight button control, and one button per effect-look pad.

The device treats one write as the press. Factory reset and SD card format are created
disabled, and the press is refused until Expert mode is on.

A pad's unique id is the preset slot, so a renamed look keeps the same entity.
"""

from __future__ import annotations

from functools import partial

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MoonLightConfigEntry, MoonLightCoordinator
from .entity import (
    MoonLightEntity,
    Wanted,
    WantedEntity,
    async_setup_synced_platform,
    control_entities,
    home_assistant_error,
    object_id_for,
)
from .exceptions import MoonLightError
from .models import Control, Look, preset_name

PARALLEL_UPDATES = 1

_CONTROL = "Control"


def _provide(coordinator: MoonLightCoordinator) -> Wanted:
    """A button per button control, and one pad per filled effect slot while Control exists."""
    wanted = control_entities(coordinator, "button", MoonLightButton)
    if coordinator.module(_CONTROL) is not None:
        for look in coordinator.data.looks:
            wanted[MoonLightPadButton.unique_id_for(coordinator.mac, look.slot)] = WantedEntity(
                module=_CONTROL,
                build=partial(MoonLightPadButton, coordinator, look.slot),
                original_name=preset_name(look.slot, look.name),
            )
    return wanted


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MoonLightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a button for every button control, and one per filled effect pad."""
    await async_setup_synced_platform("button", _provide)(hass, entry, async_add_entities)


class MoonLightButton(MoonLightEntity, ButtonEntity):
    """One button control."""

    def __init__(self, coordinator: MoonLightCoordinator, control: Control) -> None:
        """Bind the button."""
        super().__init__(coordinator, control.module, control.name)

    async def async_press(self) -> None:
        """Press the button. The value is a placeholder. The device runs the action."""
        await self._async_write(1)


class MoonLightPadButton(CoordinatorEntity[MoonLightCoordinator], ButtonEntity):
    """One filled effect pad. Pressing it applies that look."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:gesture-tap-button"

    def __init__(self, coordinator: MoonLightCoordinator, slot: int) -> None:
        """Bind the button to one preset slot on the Control device."""
        super().__init__(coordinator)
        self._slot = slot
        self._attr_unique_id = self.unique_id_for(coordinator.mac, slot)
        self._attr_device_info = coordinator.async_device_info(_CONTROL)

    @property
    def suggested_object_id(self) -> str:
        """The entity id is `<device name> <pad name>`, see `object_id_for`."""
        return object_id_for(self._attr_device_info, self.name)

    @staticmethod
    def unique_id_for(mac: str, slot: int) -> str:
        """`{mac}_pad_{slot}`. The Pro card collects pads by the `moonlight` attribute and `slot`."""
        return f"{mac}_pad_{slot}"

    def _look(self) -> Look | None:
        for look in self.coordinator.data.looks:
            if look.slot == self._slot:
                return look
        return None

    @property
    def name(self) -> str:
        """The preset bank, the pad's place, and the name on the pad. A rename keeps the slot."""
        look = self._look()
        return preset_name(self._slot, look.name if look is not None else None)

    @property
    def extra_state_attributes(self) -> dict[str, int | str]:
        """The Pro card lists pads by `slot`. The registry does not send the unique id."""
        return {"moonlight": "pad", "slot": self._slot}

    @property
    def available(self) -> bool:
        """Unavailable while the socket is down or the pad is empty."""
        return super().available and self.coordinator.connected and self._look() is not None

    async def async_press(self) -> None:
        """Apply the look in this slot."""
        look = self._look()
        if look is None:
            return
        try:
            await self.coordinator.async_apply_look(look.name)
        except MoonLightError as err:
            raise home_assistant_error(err, look=look.name) from err

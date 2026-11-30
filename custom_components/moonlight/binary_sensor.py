"""The connectivity sensor. It stays available while the socket is down, so it can read off."""

from __future__ import annotations

from functools import partial

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import MoonLightConfigEntry, MoonLightCoordinator
from .entity import (
    MoonLightEntity,
    Wanted,
    WantedEntity,
    async_setup_synced_platform,
    control_entities,
    object_id_for,
)
from .models import Control

PARALLEL_UPDATES = 0


def _provide(coordinator: MoonLightCoordinator) -> Wanted:
    """The endpoint connectivity sensor, and a sensor for every read-only bool."""
    wanted = control_entities(coordinator, "binary_sensor", MoonLightBinarySensor)
    wanted[MoonLightConnectedSensor.unique_id_for(coordinator.mac)] = WantedEntity(
        module=None,
        build=partial(MoonLightConnectedSensor, coordinator),
    )
    return wanted


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MoonLightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the endpoint connectivity sensor, and a sensor for every read-only bool."""
    await async_setup_synced_platform("binary_sensor", _provide)(hass, entry, async_add_entities)


class MoonLightConnectedSensor(BinarySensorEntity):
    """Whether `/ws` is open. This entity is on the endpoint device."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: MoonLightCoordinator) -> None:
        """Bind the sensor to the coordinator without using control availability."""
        self.coordinator = coordinator
        self._attr_unique_id = self.unique_id_for(coordinator.mac)
        self._attr_device_info = coordinator.async_device_info(None)

    @property
    def suggested_object_id(self) -> str:
        """The entity id is `<device name> Connected`, see `object_id_for`."""
        return object_id_for(self._attr_device_info, "Connected")

    @staticmethod
    def unique_id_for(mac: str) -> str:
        """`{mac}_connected`."""
        return f"{mac}_connected"

    @property
    def is_on(self) -> bool:
        """True while the WebSocket is subscribed."""
        return self.coordinator.connected

    async def async_added_to_hass(self) -> None:
        """Update when the coordinator publishes, including a socket drop."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self._handle))

    def _handle(self) -> None:
        self.async_write_ha_state()


class MoonLightBinarySensor(MoonLightEntity, BinarySensorEntity):
    """A read-only bool."""

    def __init__(self, coordinator: MoonLightCoordinator, control: Control) -> None:
        """Bind the sensor."""
        super().__init__(coordinator, control.module, control.name)

    @property
    def is_on(self) -> bool | None:
        """The bool, when the device sent one."""
        control = self.control
        if control is None or not isinstance(control.value, bool):
            return None
        return control.value

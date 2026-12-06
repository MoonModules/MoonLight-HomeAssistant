"""Base entity for one MoonLight control.

The control's type decides the platform. The entity reads the live value from the
coordinator, so a patch moves the state without the entity knowing the socket exists.
A control the device removes is removed here too.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN, PATH_MARK
from .coordinator import MoonLightConfigEntry, MoonLightCoordinator
from .exceptions import (
    MoonLightCommandError,
    MoonLightConnectionError,
    MoonLightError,
    MoonLightExpertError,
    MoonLightResponseError,
)
from .models import Control, card_path, entity_name, is_destructive

# Expert and developer controls exist, and they start disabled so the device page stays readable.
_MODE_USER = 0


def object_id_for(device_info: Any, name: str) -> str:
    """`<device name> <entity name>` as the suggested entity id.

    Home Assistant prefixes a child device's parent name to a generated entity id. The instance name
    already leads the device name, so the suggestion carries it once and the prefix never doubles.
    """
    device_name = getattr(device_info, "name", None)
    if not isinstance(device_name, str):
        device_name = device_info["name"]
    return f"{device_name} {name}"


def _with_suggested_ids[E: Entity](platform: str, entities: list[E]) -> list[E]:
    """Set each entity's id from its suggested object id, so the instance name appears once.

    Home Assistant prefixes a child device's parent name to a generated entity id. An entity id set
    before the entity is added is taken as the suggestion and is not prefixed.
    """
    for entity in entities:
        entity.entity_id = f"{platform}.{slugify(entity.suggested_object_id)}"
    return entities


def control_unique_id(mac: str, module: str, control: str) -> str:
    """`{mac}_{module}_{control}`. The cards match `module` and `control` on the state, not this id."""
    return f"{mac}_{module}_{control}"


class MoonLightEntity(CoordinatorEntity[MoonLightCoordinator]):
    """Shared identity, availability and device for a MoonLight entity."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MoonLightCoordinator, module: str, control: str) -> None:
        """Bind the entity to one module and one control name. The value is read live."""
        super().__init__(coordinator)
        self._module = module
        self._control = control
        self._attr_unique_id = control_unique_id(coordinator.mac, module, control)
        current = coordinator.control(module, control)
        self._attr_name = entity_name(coordinator.data.modules, current) if current is not None else control
        self._attr_device_info = coordinator.async_device_info(module)
        if current is not None:
            self._apply_registry_hints(current)

    @property
    def suggested_object_id(self) -> str:
        """The entity id is `<device name> <entity name>`, see `object_id_for`."""
        return object_id_for(self._attr_device_info, self._attr_name)

    @callback
    def _handle_coordinator_update(self) -> None:
        """A new tree can move a card, which changes the entity's name."""
        current = self.control
        if current is not None:
            self._attr_name = entity_name(self.coordinator.data.modules, current)
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """`module` and `control` are how a card finds this entity. The registry does not send the unique id.

        `path` is the cards above this control, which is how the Effects card groups a layer.
        `ordinal` is the control's place on its card. `place` is that card's place under its parent.
        `kind` is the MoonLight control type, so a textarea is not drawn as one line.
        `module_type` is the module's factory type, which is how a reset finds that control's default.
        """
        current = self.control
        path = ""
        ordinal = 0
        place = 0
        kind = ""
        module_type = ""
        data = self.coordinator.data
        if current is not None and data is not None:
            path = PATH_MARK.join(card_path(data.modules, current.module))
            ordinal = current.ordinal
            kind = current.type
            module = data.modules.get(current.module)
            if module is not None:
                place = module.ordinal
                module_type = module.type
        return {
            "module": self._module,
            "control": self._control,
            "path": path,
            "ordinal": ordinal,
            "place": place,
            "kind": kind,
            "module_type": module_type,
        }

    @property
    def control(self) -> Control | None:
        """The live control, or None when the device has removed it."""
        return self.coordinator.control(self._module, self._control)

    @property
    def available(self) -> bool:
        """Unavailable while the socket is down or the control has gone."""
        control = self.control
        return (
            super().available
            and self.coordinator.connected
            and control is not None
            and control.assigned
        )

    async def _async_write(self, value: Any) -> None:
        """Send one value. A refusal is the device's reason, in the user's language file."""
        try:
            await self.coordinator.async_set_control(self._module, self._control, value)
        except MoonLightError as err:
            raise home_assistant_error(err, module=self._module, control=self._control) from err

    def _apply_registry_hints(self, control: Control) -> None:
        """Where the entity sits on the device page. Expert controls start disabled, as the UI hides them until that mode.

        A factory reset or a format starts disabled as well. Expert mode is the other gate.
        """
        if is_destructive(control):
            self._attr_entity_registry_enabled_default = False
        else:
            self._attr_entity_registry_enabled_default = control.min_mode == _MODE_USER
        if control.name == "@status" or control.min_mode >= 2:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        elif control.min_mode >= 1 or control.type == "pin":
            self._attr_entity_category = EntityCategory.CONFIG
        else:
            self._attr_entity_category = None


def home_assistant_error(
    err: MoonLightError,
    *,
    module: str = "",
    control: str = "",
    look: str | None = None,
) -> HomeAssistantError:
    """The Home Assistant error for one device failure, using the strings file."""
    if isinstance(err, MoonLightExpertError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="expert_required",
            translation_placeholders={"module": module, "control": control},
        )
    if isinstance(err, MoonLightConnectionError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="not_connected",
            translation_placeholders={"error": str(err)},
        )
    if isinstance(err, MoonLightResponseError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="request_failed",
            translation_placeholders={"error": str(err)},
        )
    if look is not None and isinstance(err, MoonLightCommandError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="unknown_look",
            translation_placeholders={"name": look, "error": str(err)},
        )
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_failed",
        translation_placeholders={"module": module, "control": control, "error": str(err)},
    )


@dataclass(frozen=True, slots=True)
class WantedEntity:
    """One entity a platform wants in the registry, and the module whose device holds it."""

    module: str | None
    build: Callable[[], Entity]
    original_name: str | None = None


type Wanted = dict[str, WantedEntity]


def control_entities(
    coordinator: MoonLightCoordinator,
    platform: str,
    entity_type: Callable[[MoonLightCoordinator, Control], MoonLightEntity],
) -> Wanted:
    """One entity per control the tree shows on this platform, keyed by unique id."""
    return {
        control_unique_id(coordinator.mac, item.module, item.name): WantedEntity(
            module=item.module,
            build=partial(entity_type, coordinator, item),
            original_name=entity_name(coordinator.data.modules, item),
        )
        for item in coordinator.controls_for(platform)
    }


def async_setup_synced_platform(
    platform: str,
    provide: Callable[[MoonLightCoordinator], Wanted],
) -> Callable[[HomeAssistant, MoonLightConfigEntry, AddEntitiesCallback], Any]:
    """Build `async_setup_entry` for a platform whose entities come from the device's tree.

    `provide` returns the entities that should exist now, keyed by unique id. Each sync
    adds the ones that appeared, removes the registry rows of the ones that are not
    provided, and moves every remaining row (enabled or disabled) onto the device its
    module sits on now. The registry is the record, so a row left by an earlier run goes
    at load, and a user's name, entity id and areas stay on every row that remains.
    """

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: MoonLightConfigEntry,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        coordinator = entry.runtime_data
        registry = er.async_get(hass)
        added: set[str] = set()

        @callback
        def _sync() -> None:
            # The tree is still unread. Removing rows here would delete the user's entities
            # on every start while the device is offline.
            if not coordinator.ready:
                return
            wanted = provide(coordinator)
            for row in er.async_entries_for_config_entry(registry, entry.entry_id):
                if row.domain != platform:
                    continue
                spec = wanted.get(row.unique_id)
                if spec is None:
                    registry.async_remove(row.entity_id)
                    continue
                changes: dict[str, Any] = {}
                device_id = coordinator.async_device_id(spec.module)
                if device_id is not None and device_id != row.device_id:
                    changes["device_id"] = device_id
                if (
                    row.disabled
                    and spec.original_name is not None
                    and spec.original_name != row.original_name
                ):
                    changes["original_name"] = spec.original_name
                if changes:
                    registry.async_update_entity(row.entity_id, **changes)
            added.intersection_update(wanted)
            fresh = [unique_id for unique_id in wanted if unique_id not in added]
            added.update(fresh)
            if fresh:
                async_add_entities(_with_suggested_ids(platform, [wanted[unique_id].build() for unique_id in fresh]))

        entry.async_on_unload(coordinator.async_add_listener(_sync))
        _sync()

    return async_setup_entry


def async_setup_control_platform(
    platform: str,
    entity_type: Callable[[MoonLightCoordinator, Control], MoonLightEntity],
) -> Callable[[HomeAssistant, MoonLightConfigEntry, AddEntitiesCallback], Any]:
    """Build `async_setup_entry` for a platform whose entities are the tree's controls alone."""
    return async_setup_synced_platform(
        platform, lambda coordinator: control_entities(coordinator, platform, entity_type)
    )

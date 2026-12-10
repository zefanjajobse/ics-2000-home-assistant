"""Platform for ICS-2000 integration."""

from __future__ import annotations

import logging
from typing import Any, override

from ics_2000.entities import scene

from homeassistant.components.scene import Scene
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.core import callback
from .coordinator import ICS200Coordinator


from . import HubConfigEntry
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HubConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup the scenes."""

    async_add_entities(
        [
            SceneEntity(entry.runtime_data, entity,
                        entry.runtime_data.hub.local_address)
            for entity in entry.runtime_data.hub.scenes
            if type(entity) is scene.Scene
        ]
    )


class SceneEntity(CoordinatorEntity[ICS200Coordinator], Scene):

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self,
        coordinator: ICS200Coordinator,
        scene_device: scene.Scene,
        local_address: str | None,
    ) -> None:
        """Initialize an scene."""
        super().__init__(coordinator, context=str(scene_device.entity_id))
        self._scene = scene_device
        self._local_address = local_address
        self._attr_unique_id = str(scene_device.entity_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, scene_device.device_data.id)},
            name=str(scene_device.name),
            sw_version=str(
                scene_device.device_data.data.get(
                    "module", {}).get("version", "")
            ),
        )

    @override
    async def async_activate(self, **kwargs: Any) -> None:
        """Activate an automation scene."""
        await self.hass.async_add_executor_job(
            self._scene.run, self._local_address is not None
        )

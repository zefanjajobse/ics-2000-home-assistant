"""Platform for ICS-2000 integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ics_2000.entities import dim_device

from . import HubConfigEntry
from .const import DOMAIN
from .coordinator import ICS200Coordinator
from .optimistic import OptimisticState

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HubConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup the lights."""
    async_add_entities(
        [
            DimmableLight(
                entry.runtime_data, entity, entry.runtime_data.hub.local_address
            )
            for entity in entry.runtime_data.hub.devices
            if type(entity) is dim_device.DimDevice
        ]
    )


class DimmableLight(CoordinatorEntity[ICS200Coordinator], LightEntity):
    """Representation of an dimmable light."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self,
        coordinator: ICS200Coordinator,
        light: dim_device.DimDevice,
        local_address: str | None,
    ) -> None:
        """Initialize an dimmable light."""
        super().__init__(coordinator, context=str(light.entity_id))
        self._light = light
        self._state: bool | None = None
        self._brightness = light.device_config.max_brightness
        self._optimistic = OptimisticState()
        self._optimistic_brightness: int | None = None
        self._attr_color_mode = ColorMode.BRIGHTNESS
        self._local_address = local_address
        self._attr_unique_id = str(light.entity_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, light.device_data.id)},
            name=str(light.name),
            model=light.device_config.model_name,
            model_id=str(light.device_data.device),
            sw_version=str(light.device_data.data.get("module", {}).get("version", "")),
        )

    @property
    def icon(self) -> str | None:
        """Icon of the entity."""
        return "mdi:lightbulb"

    @property
    def color_mode(self) -> ColorMode:
        """Set color mode for this entity."""
        return ColorMode.BRIGHTNESS

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        """Flag supported color_modes (in an array format)."""
        return {ColorMode.BRIGHTNESS}

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the light."""
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        return self._state

    @property
    def _max_brightness(self) -> int:
        """Return the device-specific maximum brightness."""
        return self._light.device_config.max_brightness or 255

    def _publish_requested_state(
        self, state: bool, brightness: int | None = None
    ) -> int:
        """Show the requested state now and return the request id."""
        self._state = state
        if brightness is not None:
            self._brightness = brightness
        self._optimistic_brightness = brightness
        generation = self._optimistic.begin()
        self.async_write_ha_state()
        return generation

    async def _send_command(self, generation: int, previous: tuple, func, *args) -> None:
        """Queue the hub command, keeping the requested state visible."""
        try:
            await self.coordinator.command_queue.run(func, *args)
        except Exception:
            if self._optimistic.fail(generation):
                self._state, self._brightness = previous
                self._optimistic_brightness = None
                self.async_write_ha_state()
            raise
        else:
            self._optimistic.finish(generation)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on without dimming, or dim an already-on light."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        if brightness is not None:
            if self._state is not True:
                return
            brightness = max(0, min(255, int(brightness)))
            dim_level = round(brightness * self._max_brightness / 255)
            previous = (self._state, self._brightness)
            generation = self._publish_requested_state(True, brightness)
            await self._send_command(
                generation, previous, self._light.dim, dim_level, False
            )
            return
        previous = (self._state, self._brightness)
        generation = self._publish_requested_state(True)
        await self._send_command(
            generation,
            previous,
            self._light.turn_on,
            self._local_address is not None,
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Instruct the light to turn off."""
        previous = (self._state, self._brightness)
        generation = self._publish_requested_state(False)
        await self._send_command(
            generation,
            previous,
            self._light.turn_off,
            self._local_address is not None,
        )

    def _read_hub_status(self) -> tuple[bool | None, int | None]:
        """Return the on/off state and brightness last reported by the hub."""
        status = self.coordinator.hub.device_statuses.get(self._light.entity_id)
        state = None
        brightness = None
        if isinstance(status, (list, tuple)):
            on_off_index = self._light.device_config.on_off_function
            dim_index = self._light.device_config.dim_function
            if (
                on_off_index is not None
                and 0 <= on_off_index < len(status)
                and status[on_off_index] is not None
            ):
                state = status[on_off_index] == 1
            if (
                dim_index is not None
                and 0 <= dim_index < len(status)
                and isinstance(status[dim_index], (int, float))
            ):
                raw_brightness = max(0, min(self._max_brightness, status[dim_index]))
                brightness = round(raw_brightness * 255 / self._max_brightness)
        return state, brightness

    def _hub_status_matches(self, state: bool | None, brightness: int | None) -> bool:
        """Return True when the hub reports the state this entity is showing."""
        if state is None or state != self._state:
            return False
        if self._optimistic_brightness is None:
            return True
        if brightness is None:
            return False
        return abs(brightness - self._optimistic_brightness) <= 1

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        state, brightness = self._read_hub_status()
        if self._optimistic.active:
            if not self._hub_status_matches(state, brightness):
                return
            self._optimistic.confirmed()
        self._state = state
        self._brightness = brightness
        self._optimistic_brightness = None
        self.async_write_ha_state()

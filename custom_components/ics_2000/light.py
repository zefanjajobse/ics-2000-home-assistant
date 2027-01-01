"""Platform for ICS-2000 integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ics_2000.entities import color_temperature_device, dim_device

from . import HubConfigEntry
from .const import DOMAIN
from .coordinator import ICS200Coordinator
from .optimistic import OptimisticState
from .queue import needs_command_pause

_LOGGER = logging.getLogger(__name__)

# Zigbee reports colour temperature in mireds (1,000,000 / kelvin).
# IKEA white-spectrum bulbs support roughly 2200 K (454 mired) to 4000 K (250 mired).
MIN_KELVIN = 2200
MAX_KELVIN = 4000


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HubConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup the lights."""
    lights: list[DimmableLight] = []
    for entity in entry.runtime_data.hub.devices:
        if isinstance(entity, color_temperature_device.ColorTemperatureDevice):
            lights.append(
                ColorTemperatureLight(
                    entry.runtime_data, entity, entry.runtime_data.hub.local_address
                )
            )
        elif isinstance(entity, dim_device.DimDevice):
            lights.append(
                DimmableLight(
                    entry.runtime_data, entity, entry.runtime_data.hub.local_address
                )
            )
    async_add_entities(lights)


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
        self._paced = needs_command_pause(light.device_config.model_name)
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

    async def _send_command(
        self, generation: int, previous: tuple, func, *args
    ) -> None:
        """Queue the hub command, keeping the requested state visible."""
        try:
            await self.coordinator.command_queue.run(func, *args, paced=self._paced)
        except Exception:
            if self._optimistic.fail(generation):
                self._state, self._brightness = previous
                self._optimistic_brightness = None
                self.async_write_ha_state()
            raise
        finally:
            # Also after a cancelled call; a failed request is no longer current here.
            self._optimistic.finish(generation)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on without dimming, or dim an already-on light."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        if brightness is None and self._paced and self._state is True:
            # A second ON starts the dimming cycle of old Kaku dimmers, so ask for the
            # current level instead of skipping: the light may be off after all.
            brightness = self._brightness or None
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

    def _read_status(self, status: list) -> tuple[bool | None, int | None]:
        """Read on/off and brightness from the status list."""
        state = None
        brightness = None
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

    def _read_hub_status(self) -> tuple[bool | None, int | None]:
        """Return the on/off state and brightness last reported by the hub."""
        status = self.coordinator.hub.device_statuses.get(self._light.entity_id)
        if isinstance(status, (list, tuple)):
            return self._read_status(list(status))
        return None, None

    def _hub_status_matches(self, state: bool | None, brightness: int | None) -> bool:
        """Return True when the hub reports the state this entity is showing."""
        if state is None or state != self._state:
            return False
        if self._optimistic_brightness is None:
            return True
        if brightness is None:
            return False
        return abs(brightness - self._optimistic_brightness) <= 1

    def _apply_reported_status(
        self, state: bool | None, brightness: int | None
    ) -> None:
        """Copy the hub status onto the entity."""
        self._state = state
        self._brightness = brightness
        self._optimistic_brightness = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        state, brightness = self._read_hub_status()
        if self._optimistic.active:
            if not self._hub_status_matches(state, brightness):
                return
            self._optimistic.confirmed()
        self._apply_reported_status(state, brightness)
        self.async_write_ha_state()


class ColorTemperatureLight(DimmableLight):
    """Representation of a dimmable light with adjustable colour temperature."""

    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN

    def __init__(
        self,
        coordinator: ICS200Coordinator,
        light: color_temperature_device.ColorTemperatureDevice,
        local_address: str | None,
    ) -> None:
        """Initialize a colour temperature light."""
        super().__init__(coordinator, light, local_address)
        self._color_temp_kelvin: int | None = None
        self._optimistic_color_mired: int | None = None
        self._reported_color_temp: int | None = None
        self._reported_color_mired: int | None = None
        self._attr_color_mode = ColorMode.COLOR_TEMP

    @property
    def color_mode(self) -> ColorMode:
        """Set color mode for this entity."""
        return ColorMode.COLOR_TEMP

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        """Flag supported color_modes (in an array format)."""
        return {ColorMode.COLOR_TEMP}

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the colour temperature in kelvin."""
        return self._color_temp_kelvin

    def _publish_requested_state(
        self, state: bool, brightness: int | None = None
    ) -> int:
        """Show the requested state and drop a colour temperature we're no longer waiting on."""
        self._optimistic_color_mired = None
        return super()._publish_requested_state(state, brightness)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on, and apply brightness and/or colour temperature if given."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
        if brightness is not None:
            brightness = max(0, min(255, int(brightness)))
        if kelvin is not None:
            kelvin = max(MIN_KELVIN, min(MAX_KELVIN, int(kelvin)))

        was_off = self._state is not True
        if not was_off and brightness is None and kelvin is None:
            return

        previous = (self._state, self._brightness, self._color_temp_kelvin)
        self._state = True
        if brightness is not None:
            self._brightness = brightness
        self._optimistic_brightness = brightness
        if kelvin is not None:
            self._color_temp_kelvin = kelvin
            self._optimistic_color_mired = round(1_000_000 / kelvin)
        else:
            self._optimistic_color_mired = None
        generation = self._optimistic.begin()
        self.async_write_ha_state()

        try:
            if was_off:
                await self.coordinator.command_queue.run(
                    self._light.turn_on,
                    self._local_address is not None,
                    paced=self._paced,
                )
            if brightness is not None:
                dim_level = round(brightness * self._max_brightness / 255)
                await self.coordinator.command_queue.run(
                    self._light.dim, dim_level, False, paced=self._paced
                )
            if kelvin is not None:
                mired = round(1_000_000 / kelvin)
                await self.coordinator.command_queue.run(
                    self._light.change_color_temperature,
                    mired,
                    False,
                    paced=self._paced,
                )
        except Exception:
            if self._optimistic.fail(generation):
                (
                    self._state,
                    self._brightness,
                    self._color_temp_kelvin,
                ) = previous
                self._optimistic_brightness = None
                self._optimistic_color_mired = None
                self.async_write_ha_state()
            raise
        finally:
            # Also after a cancelled call; a failed request is no longer current here.
            self._optimistic.finish(generation)

    def _read_hub_status(self) -> tuple[bool | None, int | None]:
        """Return hub status, clearing any colour temperature from the previous read."""
        self._reported_color_temp = None
        self._reported_color_mired = None
        return super()._read_hub_status()

    def _read_status(self, status: list) -> tuple[bool | None, int | None]:
        """Read on/off, brightness and colour temperature from the status list."""
        state, brightness = super()._read_status(status)
        self._reported_color_temp = None
        self._reported_color_mired = None
        ct_index = self._light.device_config.color_temperature_function
        if ct_index is not None and 0 <= ct_index < len(status):
            raw = status[ct_index]
            _LOGGER.debug("%s raw colour temperature value: %s", self._light.name, raw)
            if isinstance(raw, (int, float)) and raw > 0:
                self._reported_color_mired = int(round(raw))
                self._reported_color_temp = max(
                    MIN_KELVIN, min(MAX_KELVIN, round(1_000_000 / raw))
                )
        return state, brightness

    def _hub_status_matches(self, state: bool | None, brightness: int | None) -> bool:
        """Return True when on/off, brightness and colour temperature match."""
        if not super()._hub_status_matches(state, brightness):
            return False
        if self._optimistic_color_mired is None:
            return True
        if self._reported_color_mired is None:
            return False
        return abs(self._reported_color_mired - self._optimistic_color_mired) <= 1

    def _apply_reported_status(
        self, state: bool | None, brightness: int | None
    ) -> None:
        """Copy hub status, including colour temperature, onto the entity."""
        super()._apply_reported_status(state, brightness)
        if self._reported_color_temp is not None:
            self._color_temp_kelvin = self._reported_color_temp
        self._optimistic_color_mired = None

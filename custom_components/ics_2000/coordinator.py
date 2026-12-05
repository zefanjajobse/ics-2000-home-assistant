"""Example integration using DataUpdateCoordinator."""

import logging
from datetime import timedelta

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from ics_2000.hub import Hub

from .const import CONF_COMMAND_INTERVAL, DEFAULT_COMMAND_INTERVAL
from .queue import CommandQueue

_LOGGER = logging.getLogger(__name__)


class ICS200Coordinator(DataUpdateCoordinator):
    """Coordinator for updating data to and from klikaanklikuit."""

    def __init__(self, hass, config_entry, hub) -> None:
        """Initialize the klikaanklikuit coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="KlikAanKlikUit",
            config_entry=config_entry,
            update_interval=timedelta(seconds=5),
            always_update=True,
        )
        self.hub: Hub = hub
        self.command_queue = CommandQueue(
            hass,
            float(
                config_entry.options.get(
                    CONF_COMMAND_INTERVAL, DEFAULT_COMMAND_INTERVAL
                )
            ),
        )

    async def _async_update_data(self) -> dict[str, list[int]]:
        await self.hass.async_add_executor_job(self.hub.get_all_device_statuses)
        return {str(k): v for k, v in self.hub.device_statuses.items()}

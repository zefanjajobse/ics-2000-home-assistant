"""Serialize old Kaku RF commands so the ICS-2000 can deliver each one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def needs_command_pause(model_name: str | None) -> bool:
    """Return True when this device uses the old Kaku RF transmitter."""
    name = (model_name or "").casefold()
    return "zigbee" not in name and "somfy" not in name


class CommandQueue:
    """Run old Kaku commands one at a time, with a minimum gap between them."""

    def __init__(self, hass: HomeAssistant, interval: float) -> None:
        """Initialize the queue."""
        self._hass = hass
        self._interval = interval
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def run(
        self, func: Callable[..., Any], *args: Any, paced: bool = True
    ) -> Any:
        """Run a hub command. Old Kaku RF commands wait out the configured gap."""
        if not paced:
            return await self._hass.async_add_executor_job(func, *args)
        async with self._lock:
            wait = self._next_at - time.monotonic()
            if wait > 0:
                _LOGGER.debug("Waiting %.1fs before the next Kaku command", wait)
                await asyncio.sleep(wait)
            try:
                return await self._hass.async_add_executor_job(func, *args)
            finally:
                self._next_at = time.monotonic() + self._interval

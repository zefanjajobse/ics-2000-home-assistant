"""Serialize RF commands so the ICS-2000 can deliver each one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class CommandQueue:
    """Run hub commands one at a time, with a minimum gap between them."""

    def __init__(self, hass: HomeAssistant, interval: float) -> None:
        """Initialize the queue."""
        self._hass = hass
        self._interval = interval
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def run(self, func: Callable[..., Any], *args: Any) -> Any:
        """Wait for the previous command's gap, then run this one."""
        async with self._lock:
            wait = self._next_at - time.monotonic()
            if wait > 0:
                _LOGGER.debug(
                    "Waiting %.1fs before the next ICS-2000 command", wait
                )
                await asyncio.sleep(wait)
            try:
                return await self._hass.async_add_executor_job(func, *args)
            finally:
                self._next_at = time.monotonic() + self._interval

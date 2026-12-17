"""Keep a requested entity state visible until the hub status catches up."""

from __future__ import annotations

import time

# Status is polled from the cloud every few seconds and lags behind the RF send.
CATCH_UP_SECONDS = 15.0


class OptimisticState:
    """Track one requested state while its command is queued or just sent."""

    def __init__(self) -> None:
        """Start with no requested state."""
        self._generation = 0
        self._hold_until: float | None = None

    @property
    def active(self) -> bool:
        """Return True while the requested state should stay on the entity."""
        return self._generation > 0 and (
            self._hold_until is None or time.monotonic() < self._hold_until
        )

    @property
    def generation(self) -> int:
        """Return the current request id."""
        return self._generation

    def begin(self) -> int:
        """Start a new requested state and return its id."""
        self._generation += 1
        self._hold_until = None
        return self._generation

    def finish(self, generation: int) -> None:
        """Mark this request sent, and keep it up while the cloud catches up."""
        if generation == self._generation:
            self._hold_until = time.monotonic() + CATCH_UP_SECONDS

    def fail(self, generation: int) -> bool:
        """Drop this request when the command was not sent."""
        if generation != self._generation:
            return False
        self._generation = 0
        self._hold_until = None
        return True

    def confirmed(self) -> None:
        """The hub status now matches the requested state."""
        self._generation = 0
        self._hold_until = None

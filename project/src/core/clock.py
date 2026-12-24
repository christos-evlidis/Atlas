"""Monotonic session clock and stop flag for the agent loop."""

from __future__ import annotations

import threading
import time


class KillSwitch:
    """Stop flag for cancelling an active agent run."""

    def __init__(self) -> None:
        self._stopped = threading.Event()
        self.reason: str | None = None

    def trigger(self, reason: str) -> None:
        if not self._stopped.is_set():
            self.reason = reason
            self._stopped.set()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()


class SessionClock:
    """Seconds since session start on the monotonic clock."""

    def __init__(self) -> None:
        self.t0_mono = time.monotonic()

    def now(self) -> float:
        return time.monotonic() - self.t0_mono

"""Thread-safe ring buffer of timestamped frames with async change waiting."""

from __future__ import annotations

import asyncio
import threading
from collections import deque

from ..core.types import Frame


class FrameRing:
    def __init__(self, size: int = 8):
        self._frames: deque[Frame] = deque(maxlen=size)
        self._lock = threading.Lock()
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._seq = 0

    def push(self, frame: Frame) -> Frame:
        with self._lock:
            self._seq += 1
            frame.seq = self._seq
            self._frames.append(frame)
            waiters, self._waiters = self._waiters, set()
        for loop, ready in waiters:
            try:
                loop.call_soon_threadsafe(ready.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise
        return frame

    def newest(self) -> Frame | None:
        with self._lock:
            return self._frames[-1] if self._frames else None

    async def wait_for(self, predicate, timeout: float) -> Frame | None:
        """Wait for a matching frame."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            with self._lock:
                for f in self._frames:
                    if predicate(f):
                        return f
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                ready = asyncio.Event()
                self._waiters.add((loop, ready))
            try:
                async with asyncio.timeout_at(deadline):
                    await ready.wait()
            except TimeoutError:
                continue
            finally:
                with self._lock:
                    self._waiters.discard((loop, ready))

    async def wait_first(self, timeout: float = 5.0) -> Frame | None:
        return await self.wait_for(lambda _f: True, timeout)

    async def wait_change_after(self, t: float, timeout: float) -> Frame | None:
        """Wait for the first changed frame captured after `t`."""
        return await self.wait_for(lambda f: f.changed and f.t > t, timeout)

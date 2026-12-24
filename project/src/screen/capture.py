"""Continuous change-gated capture loop on a background thread (zero pre-encoding)."""

from __future__ import annotations

import threading
import time

from PIL import Image

from ..core.clock import SessionClock
from ..core.types import DisplayGeometry, Frame
from .gate import ChangeGate
from .ring import FrameRing


class Capturer:
    """Grabs the chosen display at up to `fps` and pushes changed (or heartbeat) frames into a FrameRing."""

    def __init__(
        self,
        backend,
        display: DisplayGeometry,
        clock: SessionClock,
        ring: FrameRing | None = None,
        *,
        fps: float = 4.0,
        gate: ChangeGate | None = None,
    ):
        self.backend = backend
        self.display = display
        self.clock = clock
        self.ring = ring or FrameRing()
        self.fps = fps
        self.gate = gate or ChangeGate()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def push_image(self, img: Image.Image) -> Frame:
        """Push an already-grabbed image (such as a speech-end prescan) into the ring."""
        t = self.clock.now()
        self.gate.check(img, t)
        frame = Frame(
            width=img.width,
            height=img.height,
            t=t,
            display=self.display,
            changed=True,
            image=img,
        )
        self.ring.push(frame)
        return frame

    def capture_once(self) -> Frame | None:
        t = self.clock.now()
        img: Image.Image = self.backend.grab(self.display)
        keep, changed, _score = self.gate.check(img, t)
        if not keep:
            return None
        frame = Frame(
            width=img.width,
            height=img.height,
            t=t,
            display=self.display,
            changed=changed,
            image=img,
        )
        self.ring.push(frame)
        return frame

    def capture_loop(self) -> None:
        period = 1.0 / max(self.fps, 0.1)
        while not self._stop.is_set():
            start = time.monotonic()
            try:
                self.capture_once()
            except Exception:
                pass
            elapsed = time.monotonic() - start
            self._stop.wait(max(0.0, period - elapsed))

    def start(self) -> "Capturer":
        if self._thread is None:
            self._thread = threading.Thread(target=self.capture_loop, name="atlas-capture", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

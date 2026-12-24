"""Windows screen capture backend using mss."""

from __future__ import annotations

import threading

from PIL import Image

from ..core.types import DisplayGeometry


class CaptureError(RuntimeError):
    pass


class MSSBackend:
    name = "mss"

    def __init__(self) -> None:
        import mss

        # mss objects are thread-affine on Windows: cache one instance per thread.
        self._mss = mss.MSS
        self._tl = threading.local()

    def get_capture_context(self):
        sct = getattr(self._tl, "sct", None)
        if sct is None:
            sct = self._mss()
            self._tl.sct = sct
        return sct

    def grab_region(self, region: dict[str, int]) -> Image.Image:
        try:
            shot = self.get_capture_context().grab(region)
        except Exception:
            try:
                old = getattr(self._tl, "sct", None)
                if old is not None:
                    old.close()
            except Exception:
                pass
            self._tl.sct = self._mss()
            shot = self._tl.sct.grab(region)
        pixels = getattr(shot, "raw", None)
        if pixels is None:
            pixels = shot.bgra
        return Image.frombytes("RGB", shot.size, pixels, "raw", "BGRX")

    def grab(self, display: DisplayGeometry) -> Image.Image:
        region = {
            "left": int(display.x),
            "top": int(display.y),
            "width": int(display.width_pt),
            "height": int(display.height_pt),
        }
        return self.grab_region(region)


def make_backend() -> MSSBackend:
    try:
        return MSSBackend()
    except Exception as exc:
        raise CaptureError(f"mss unavailable: {exc}") from exc

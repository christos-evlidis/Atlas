"""Win32 system cursor guard: hides all OS cursor shapes and restores shape/position when done."""

from __future__ import annotations

import atexit
import ctypes
import threading

from ..core.win32 import ensure_dpi_aware

_SPI_SETCURSORS = 0x0057
_OCR_IDS = (
    32512,  # OCR_NORMAL
    32513,  # OCR_IBEAM
    32514,  # OCR_WAIT
    32515,  # OCR_CROSS
    32516,  # OCR_UP
    32642,  # OCR_SIZENWSE
    32643,  # OCR_SIZENESW
    32644,  # OCR_SIZEWE
    32645,  # OCR_SIZENS
    32646,  # OCR_SIZEALL
    32648,  # OCR_NO
    32649,  # OCR_HAND
    32650,  # OCR_APPSTARTING
    32651,  # OCR_HELP
)


class CursorPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class SystemCursorGuard:
    """Keeps the Windows system cursor invisible while Atlas controls the pointer, then restores it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hidden = False
        self._orig_pos: tuple[int, int] | None = None
        atexit.register(self.restore)

    def hide_and_save(self) -> None:
        with self._lock:
            if self._hidden:
                return
            try:
                ensure_dpi_aware()
                u32 = ctypes.windll.user32
                pt = CursorPoint()
                if u32.GetCursorPos(ctypes.byref(pt)):
                    self._orig_pos = (pt.x, pt.y)
                and_mask = (ctypes.c_ubyte * 4)(0xFF, 0xFF, 0xFF, 0xFF)
                xor_mask = (ctypes.c_ubyte * 4)(0x00, 0x00, 0x00, 0x00)
                for ocr_id in _OCR_IDS:
                    hcur = u32.CreateCursor(0, 0, 0, 1, 1, and_mask, xor_mask)
                    if hcur:
                        u32.SetSystemCursor(hcur, ocr_id)
                self._hidden = True
            except Exception:
                self._hidden = False
                self._orig_pos = None

    def restore(self) -> None:
        with self._lock:
            if not self._hidden:
                return
            self._hidden = False
            try:
                ensure_dpi_aware()
                u32 = ctypes.windll.user32
                u32.SystemParametersInfoW(_SPI_SETCURSORS, 0, None, 0)
                if self._orig_pos is not None:
                    u32.SetCursorPos(self._orig_pos[0], self._orig_pos[1])
            except Exception:
                pass
            self._orig_pos = None

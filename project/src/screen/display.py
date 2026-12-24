"""Windows display enumeration and cursor position via Win32."""

from __future__ import annotations

import ctypes
import re
from ctypes import wintypes

from ..core.win32 import ensure_dpi_aware
from ..core.types import DisplayGeometry

MONITORINFOF_PRIMARY = 1

user32 = ctypes.WinDLL("user32", use_last_error=True)


class MonitorInfoEx(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


MONITOR_ENUM_PROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfoEx)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITOR_ENUM_PROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL


def extract_display_number(device: str, fallback: int) -> int:
    match = re.search(r"(\d+)$", device or "")
    return int(match.group(1)) if match else fallback


def list_displays() -> list[DisplayGeometry]:
    ensure_dpi_aware()
    found: list[DisplayGeometry] = []

    def collect(hmonitor, _hdc, _rect, _lparam):
        info = MonitorInfoEx()
        info.cbSize = ctypes.sizeof(MonitorInfoEx)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True
        rect = info.rcMonitor
        found.append(
            DisplayGeometry(
                display_id=extract_display_number(info.szDevice, len(found) + 1),
                x=float(rect.left),
                y=float(rect.top),
                width_pt=float(rect.right - rect.left),
                height_pt=float(rect.bottom - rect.top),
                is_main=bool(info.dwFlags & MONITORINFOF_PRIMARY),
            )
        )
        return True

    callback = MONITOR_ENUM_PROC(collect)
    if not user32.EnumDisplayMonitors(None, None, callback, 0):
        raise OSError(ctypes.get_last_error(), "EnumDisplayMonitors failed")
    found.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return found


def cursor_position() -> tuple[float, float]:
    ensure_dpi_aware()
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
    return float(point.x), float(point.y)


def display_at(x: float, y: float, displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    for d in displays or list_displays():
        if d.x <= x < d.x + d.width_pt and d.y <= y < d.y + d.height_pt:
            return d
    return None


def pick_display(index: int = 0) -> DisplayGeometry:
    """index 0 = display under the cursor; 1..N = sorted list (main first)."""
    displays = list_displays()
    if not displays:
        raise RuntimeError("no active display: the screen is asleep or locked, wake it and retry")
    if index > 0:
        return displays[min(index, len(displays)) - 1]
    x, y = cursor_position()
    return display_at(x, y, displays) or displays[0]

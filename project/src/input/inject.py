"""Live input injection on Windows via SendInput (ctypes, no new dependencies).

Every event carries OUR_TAG in dwExtraInfo so agent input stays distinct from user input.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Callable

from ..core.logger import log_flow
from ..core.win32 import OUR_TAG, ensure_dpi_aware
from .events import OSEvent
from .keys import EXTENDED_VKS, VK_NAMES

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class InputUnion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", InputUnion)]


def build_mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return inp


def build_key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
    return inp


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Virtual-screen pixel -> SendInput ABSOLUTE 0..65535 coordinates."""

    def scale_axis(value: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((value - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return scale_axis(x, left, width), scale_axis(y, top, height)


TYPE_GAP_S = 0.003

BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}


class WindowsBackend:
    """Win32 SendInput backend with optional drop-cursor pointer callback."""

    name = "sendinput"
    max_type_chars = 1_000

    def __init__(self, on_pointer: Callable[..., None] | None = None) -> None:
        ensure_dpi_aware()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT
        self._on_pointer = on_pointer
        self._last_fly: tuple[float, float] | None = None

    def reset_pointer(self) -> None:
        """Clear cached cursor position between tasks so the next flight starts from the Atlas."""
        self._last_fly = None

    def dispatch_inputs(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        array = (INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                err or 1,
                f"SendInput failed ({sent}/{len(inputs)} events); the target window may be elevated (UIPI)",
            )

    def get_virtual_screen(self) -> tuple[int, int, int, int]:
        metrics = self._user32.GetSystemMetrics
        return (
            metrics(SM_XVIRTUALSCREEN),
            metrics(SM_YVIRTUALSCREEN),
            metrics(SM_CXVIRTUALSCREEN),
            metrics(SM_CYVIRTUALSCREEN),
        )

    def build_move_inputs(self, x: float, y: float) -> list[INPUT]:
        left, top, width, height = self.get_virtual_screen()
        nx, ny = normalize_absolute(x, y, left, top, width, height)
        return [build_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)]

    def build_key_inputs(self, vk: int, up: bool) -> list[INPUT]:
        scan = int(self._user32.MapVirtualKeyW(vk, 0)) & 0xFF
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return [build_key_input(vk=vk, scan=scan, flags=flags)]

    def post(self, e: OSEvent) -> None:
        log_flow("act", f"{e.kind} x={e.x} y={e.y} key={e.key} btn={e.button}")
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind in {"mouse_move", "mouse_drag", "mouse_down", "mouse_up", "scroll"}:
            if e.x is not None and e.y is not None and e.kind in {"mouse_move", "mouse_down", "mouse_drag"}:
                pos = (float(e.x), float(e.y))
                if pos != self._last_fly:
                    self._last_fly = pos
                    if self._on_pointer is not None:
                        try:
                            is_drag = e.kind == "mouse_drag"
                            self._on_pointer(pos[0], pos[1], is_drag)
                            if not is_drag:
                                time.sleep(0.25)
                        except Exception:
                            pass
            inputs: list[INPUT] = []
            if e.x is not None and e.y is not None:
                if e.kind == "mouse_down":
                    # Brief hover settle lets dynamic controls highlight cleanly right before click.
                    self.dispatch_inputs(self.build_move_inputs(e.x, e.y))
                    time.sleep(0.05)
                else:
                    inputs += self.build_move_inputs(e.x, e.y)
            if e.kind == "mouse_down":
                if e.button not in BUTTON_DOWN:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(build_mouse_input(BUTTON_DOWN[e.button]))
            elif e.kind == "mouse_up":
                if e.button not in BUTTON_UP:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(build_mouse_input(BUTTON_UP[e.button]))
            elif e.kind == "scroll":
                if e.dy:
                    inputs.append(build_mouse_input(MOUSEEVENTF_WHEEL, data=e.dy * WHEEL_DELTA))
                if e.dx:
                    inputs.append(build_mouse_input(MOUSEEVENTF_HWHEEL, data=-e.dx * WHEEL_DELTA))
            self.dispatch_inputs(inputs)
            return
        if e.kind in {"key_down", "key_up"}:
            vk = VK_NAMES.get(e.key or "")
            if vk is None:
                raise ValueError(f"unavailable key on Windows: {e.key!r}")
            self.dispatch_inputs(self.build_key_inputs(vk, up=e.kind == "key_up"))
            return
        if e.kind == "unicode":
            # Send one character per SendInput call so Windows controls don't drop or repeat characters.
            text = (e.text or "").replace("\r\n", "\n")
            for n, ch in enumerate(text):
                if n:
                    time.sleep(TYPE_GAP_S)
                inputs = []
                vk = VK_NAMES["return"] if ch in ("\n", "\r") else VK_NAMES["tab"] if ch == "\t" else None
                if vk is not None:
                    inputs.extend(self.build_key_inputs(vk, up=False))
                    inputs.extend(self.build_key_inputs(vk, up=True))
                else:
                    units = ch.encode("utf-16-le")
                    for i in range(0, len(units), 2):
                        code_unit = units[i] | (units[i + 1] << 8)
                        inputs.append(build_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                        inputs.append(build_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
                self.dispatch_inputs(inputs)
            if text:
                time.sleep(0.004)
            return
        raise ValueError(f"unknown event kind {e.kind}")


def make_input_backend(on_pointer: Callable[..., None] | None = None) -> WindowsBackend:
    return WindowsBackend(on_pointer=on_pointer)

"""Small Win32 helpers shared by the Windows-only backends.

ctypes only: no new dependency, and nothing here is imported on other platforms
except for the shared tag constant (which is plain data).
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020

# Marks our own injected events in dwExtraInfo so the input hook can tell
# agent input from real user input, like Quartz's kCGEventSourceUserData tag.
OUR_TAG = 0x05C7D1FE

_DPI_AWARE = False


def ensure_dpi_aware() -> None:
    """Put the process in per-monitor DPI-aware mode (once).

    Display rects, cursor positions and mouse injection then all share the
    same physical virtual-screen pixel space instead of being virtualized by
    Windows at non-100% scaling.
    """
    global _DPI_AWARE
    if _DPI_AWARE or sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # Windows 10 1703+ supports per-monitor awareness v2.
    set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if set_context and set_context(ctypes.c_void_p(-4)):
        _DPI_AWARE = True
        return

    # Earlier builds support v1. If the host already set a DPI mode, Windows
    # rejects changes. Verify that the current mode still gives physical pixels.
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
    per_monitor = 2
    if shcore.SetProcessDpiAwareness(per_monitor) != 0:
        current = ctypes.c_int()
        if shcore.GetProcessDpiAwareness(None, ctypes.byref(current)) != 0 or current.value != per_monitor:
            raise RuntimeError("Per-monitor DPI awareness unavailable. Run Atlas in a fresh Python process.")
    _DPI_AWARE = True


def terminate_python_pid(pid: int) -> None:
    """Terminate an older Atlas/Python process via Win32 ctypes without spawning a shell."""
    if pid <= 0 or sys.platform != "win32":
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_TERMINATE = 0x0001
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE, False, pid)
    if not handle:
        return
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = ctypes.c_uint(len(buf))
        if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            exe = buf.value.lower().rsplit("\\", 1)[-1]
            if exe.startswith(("python", "atlas")):
                k32.TerminateProcess(handle, 1)
    finally:
        k32.CloseHandle(handle)


def replace_previous_instance(pid_file: Path) -> None:
    """Terminate any prior Atlas instance listed in `pid_file` and record the current PID."""
    my_pid = os.getpid()
    parent_pid = os.getppid()
    if pid_file.is_file():
        try:
            for raw in pid_file.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if raw.isdigit():
                    pid = int(raw)
                    if pid not in (my_pid, parent_pid):
                        terminate_python_pid(pid)
        except Exception:
            pass
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{my_pid}\n", encoding="utf-8")
    except Exception:
        pass


def exclude_from_capture(hwnd: int) -> bool:
    """Hide a visual overlay HWND from screen capture APIs while keeping it visible on screen."""
    if not hwnd or sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.SetWindowDisplayAffinity(int(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def set_click_through(hwnd: int, enabled: bool) -> None:
    """Toggle WS_EX_TRANSPARENT so injected clicks pass through Atlas to windows underneath."""
    if not hwnd or sys.platform != "win32":
        return
    try:
        u32 = ctypes.windll.user32
        ex = u32.GetWindowLongW(int(hwnd), GWL_EXSTYLE)
        new_ex = (ex | WS_EX_TRANSPARENT) if enabled else (ex & ~WS_EX_TRANSPARENT)
        if new_ex != ex:
            u32.SetWindowLongW(int(hwnd), GWL_EXSTYLE, new_ex)
            u32.SetWindowPos(int(hwnd), 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
    except Exception:
        pass


def foreground_window_handle() -> int:
    """Return the current Win32 foreground HWND, or 0 if unavailable."""
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def foreground_window() -> tuple[str, str]:
    """Return (window_title, executable_name) for the current foreground window."""
    if sys.platform != "win32":
        return ("", "")
    try:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        fg = u32.GetForegroundWindow()
        if not fg:
            return ("", "")
        tbuf = ctypes.create_unicode_buffer(256)
        n = u32.GetWindowTextW(fg, tbuf, 256)
        title = tbuf.value[:n].strip() if n else ""
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        exe = ""
        if pid.value:
            handle = k32.OpenProcess(0x1000, False, pid.value)
            if handle:
                try:
                    pbuf = ctypes.create_unicode_buffer(260)
                    sz = wintypes.DWORD(260)
                    if k32.QueryFullProcessImageNameW(handle, 0, pbuf, ctypes.byref(sz)):
                        exe = pbuf.value.rsplit("\\", 1)[-1]
                finally:
                    k32.CloseHandle(handle)
        return (title, exe)
    except Exception:
        return ("", "")

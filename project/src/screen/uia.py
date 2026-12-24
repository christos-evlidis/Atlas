"""Windows COM UI Automation tree inspection for uncovered visible windows + taskbar."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from ..core.logger import log_flow


@dataclass(frozen=True)
class UiaMap:
    """Snapshot of the current Windows UI Automation elements and foreground metadata."""

    text: str
    count: int
    fg_hwnd: int = 0
    fg_count: int = 0


_UIA_TL = threading.local()
_UIA_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="atlas-uia")
_SKIP_UIA_CLASSES: set[str] = {
    "Chrome_WidgetWin_0",
    "Chrome_WidgetWin_1",
    "MozillaWindowClass",
}
_SKIP_WINDOW_CLASSES: set[str] = {
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Progman",
    "WorkerW",
}
_SKIP_BACKGROUND_CLASSES: set[str] = {
    "Windows.UI.Core.CoreWindow",
}
_SKIP_WINDOW_TITLES: set[str] = {
    "Program Manager",
    "Windows Input Experience",
}
_WOKEN_HWNDS: set[int] = set()

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080

_TYPE_NAMES = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Link",
    50007: "ListItem",
    50011: "MenuItem",
    50015: "Slider",
    50018: "Tab",
    50019: "TabItem",
    50024: "TreeItem",
}


def get_uia_context():
    """Return cached per-thread (UIAutomationClient, uia, or_cond) tuple."""
    cached = getattr(_UIA_TL, "ctx", None)
    if cached is not None:
        return cached
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    UIAutomationClient = comtypes.client.GetModule("UIAutomationCore.dll")
    uia = comtypes.CoCreateInstance(
        UIAutomationClient.CUIAutomation._reg_clsid_,
        interface=UIAutomationClient.IUIAutomation,
    )
    conds = [uia.CreatePropertyCondition(UIAutomationClient.UIA_ControlTypePropertyId, tid) for tid in _TYPE_NAMES]
    or_cond = uia.CreateOrConditionFromArray(conds)
    cached = (UIAutomationClient, uia, or_cond)
    _UIA_TL.ctx = cached
    return cached


def get_window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    n = ctypes.windll.user32.GetClassNameW(hwnd, buf, 128)
    return buf.value[:n] if n else ""


def format_slider_span(left: float, top: float, right: float, bottom: float, span_w: int, span_h: int) -> str:
    """Format normalized track bounds for horizontal or vertical Slider controls."""
    if (right - left) >= (bottom - top):
        x1 = min(999, max(0, round(left * 1000.0 / max(1, span_w))))
        x2 = min(999, max(0, round(right * 1000.0 / max(1, span_w))))
        return f" x=[{x1}..{x2}]"
    y1 = min(999, max(0, round(top * 1000.0 / max(1, span_h))))
    y2 = min(999, max(0, round(bottom * 1000.0 / max(1, span_h))))
    return f" y=[{y1}..{y2}]"


def subtract_rect(
    rects: list[tuple[int, int, int, int]],
    cut: tuple[int, int, int, int],
) -> list[tuple[int, int, int, int]]:
    """Subtract an occluding rectangle from a list of visible rectangles."""
    cl, ct, cr, cb = cut
    out: list[tuple[int, int, int, int]] = []
    for l, t, r, b in rects:
        if cr <= l or cl >= r or cb <= t or ct >= b:
            out.append((l, t, r, b))
            continue
        if ct > t:
            out.append((l, t, r, ct))
        if cb < b:
            out.append((l, cb, r, b))
        mt = max(t, ct)
        mb = min(b, cb)
        if cl > l and mb > mt:
            out.append((l, mt, cl, mb))
        if cr < r and mb > mt:
            out.append((cr, mt, r, mb))
    return out


def point_is_occluded(px: float, py: float, occluders: list[tuple[int, int, int, int]]) -> bool:
    """Return True if point (px, py) lies behind any higher Z-order window."""
    return any(l <= px < r and t <= py < b for l, t, r, b in occluders)


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if Windows DWM marks the window as cloaked (hidden/virtual-desktop UWP)."""
    try:
        cloaked = ctypes.c_int(0)
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def get_visible_window_rect(hwnd: int, screen_w: int, screen_h: int) -> tuple[int, int, int, int] | None:
    """Return DWM visible frame bounds clipped to the screen, or None if too small."""
    rect = wintypes.RECT()
    try:
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr != 0:
            if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
    except Exception:
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    l = max(0, int(rect.left))
    t = max(0, int(rect.top))
    r = min(screen_w, int(rect.right))
    b = min(screen_h, int(rect.bottom))
    if (r - l) < 40 or (b - t) < 40:
        return None
    return (l, t, r, b)


def list_uncovered_windows(
    screen_w: int,
    screen_h: int,
    fg_hwnd: int,
    max_windows: int = 6,
) -> list[tuple[int, str, list[tuple[int, int, int, int]]]]:
    """Enumerate top-level visible windows in Z-order and return those with uncovered screen area."""
    user32 = ctypes.windll.user32
    my_pid = os.getpid()
    raw_windows: list[tuple[int, str, tuple[int, int, int, int]]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_window(hwnd, _):
        h = int(hwnd or 0)
        if not h or not user32.IsWindowVisible(h) or user32.IsIconic(h):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value == my_pid:
            return True
        ex_style = int(user32.GetWindowLongW(h, _GWL_EXSTYLE))
        if ex_style & _WS_EX_TRANSPARENT:
            return True
        cls_name = get_window_class(h)
        if cls_name in _SKIP_WINDOW_CLASSES or (h != fg_hwnd and cls_name in _SKIP_BACKGROUND_CLASSES):
            return True
        if is_window_cloaked(h):
            return True
        tbuf = ctypes.create_unicode_buffer(256)
        n = user32.GetWindowTextW(h, tbuf, 256)
        title = tbuf.value[:n].strip() if n else ""
        if h != fg_hwnd and ((ex_style & _WS_EX_TOOLWINDOW) or not title or title in _SKIP_WINDOW_TITLES):
            return True
        rect = get_visible_window_rect(h, screen_w, screen_h)
        if rect is None:
            return True
        raw_windows.append((h, title, rect))
        return True

    user32.EnumWindows(enum_window, 0)

    uncovered: list[tuple[int, str, list[tuple[int, int, int, int]]]] = []
    occluders: list[tuple[int, int, int, int]] = []
    for h, title, rect in raw_windows:
        remaining = [rect]
        for occ in occluders:
            remaining = subtract_rect(remaining, occ)
            if not remaining:
                break
        vis_area = sum((r - l) * (b - t) for l, t, r, b in remaining)
        if vis_area >= 2500 or h == fg_hwnd:
            uncovered.append((h, title, list(occluders)))
        occluders.append(rect)
        if len(uncovered) >= max_windows:
            break

    # Include banded Shell/XAML foreground flyouts (e.g. Quick settings, Start/Search) omitted by EnumWindows.
    if fg_hwnd and not any(h == fg_hwnd for h, _, _ in uncovered):
        fg_cls = get_window_class(fg_hwnd)
        fg_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
        if (
            fg_pid.value != my_pid
            and user32.IsWindowVisible(fg_hwnd)
            and not user32.IsIconic(fg_hwnd)
            and fg_cls not in _SKIP_WINDOW_CLASSES
            and not is_window_cloaked(fg_hwnd)
        ):
            tbuf = ctypes.create_unicode_buffer(256)
            n = user32.GetWindowTextW(fg_hwnd, tbuf, 256)
            fg_title = tbuf.value[:n].strip() if n else ""
            if fg_title not in _SKIP_WINDOW_TITLES:
                uncovered.insert(0, (fg_hwnd, fg_title, []))
    return uncovered


def collect_uia_boxes(
    screen_w: int,
    screen_h: int,
    img_w: int,
    img_h: int,
    max_items: int = 36,
) -> list[dict[str, Any]]:
    """Query native foreground window + taskbar for vision SoM bounding boxes."""
    try:
        UIAutomationClient, uia, or_cond = get_uia_context()

        roots: list[tuple[bool, str, Any]] = []
        fg = ctypes.windll.user32.GetForegroundWindow()
        fg_cls = get_window_class(fg) if fg else ""
        if fg and fg_cls not in _SKIP_UIA_CLASSES:
            roots.append((True, fg_cls, uia.ElementFromHandle(fg)))
        taskbar = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
        if taskbar and taskbar != fg:
            roots.append((False, "Shell_TrayWnd", uia.ElementFromHandle(taskbar)))
        if not roots:
            return []

        sx = img_w / max(1, screen_w)
        sy = img_h / max(1, screen_h)
        seen_centers: set[tuple[int, int]] = set()
        results: list[dict[str, Any]] = []
        t0 = time.monotonic()

        for is_fg, cls_name, root in roots:
            if not root or (time.monotonic() - t0) > 0.08:
                break
            t_find = time.monotonic()
            elems = root.FindAll(UIAutomationClient.TreeScope_Descendants, or_cond)
            if is_fg and cls_name and (time.monotonic() - t_find) > 0.12:
                _SKIP_UIA_CLASSES.add(cls_name)
            total = min(elems.Length, 200)
            for i in range(total):
                if len(results) >= max_items or (time.monotonic() - t0) > 0.06:
                    break
                try:
                    el = elems.GetElement(i)
                    if el.CurrentIsOffscreen:
                        continue
                    r = el.CurrentBoundingRectangle
                    w_px = r.right - r.left
                    h_px = r.bottom - r.top
                    if w_px < 8 or h_px < 8 or w_px > screen_w * 0.85 or h_px > screen_h * 0.7:
                        continue
                    if r.right <= 0 or r.bottom <= 0 or r.left >= screen_w or r.top >= screen_h:
                        continue
                    name = (el.CurrentName or "").strip().replace("\n", " ")
                    if not name:
                        continue
                    bx = max(0, int(round(r.left * sx)))
                    by = max(0, int(round(r.top * sy)))
                    bw = max(4, int(round(w_px * sx)))
                    bh = max(4, int(round(h_px * sy)))
                    cx = min(img_w - 1, bx + bw // 2)
                    cy = min(img_h - 1, by + bh // 2)
                    bucket = (cx // 10, cy // 10)
                    if bucket in seen_centers:
                        continue
                    seen_centers.add(bucket)
                    ctype = _TYPE_NAMES.get(el.CurrentControlType, "Ctrl")
                    span = format_slider_span(bx, by, bx + bw, by + bh, img_w, img_h) if el.CurrentControlType == 50015 else ""
                    results.append({
                        "id": len(results) + 1,
                        "type": ctype,
                        "name": name[:36],
                        "x": bx, "y": by, "w": bw, "h": bh,
                        "cx": cx, "cy": cy,
                        "span": span,
                    })
                except Exception:
                    continue
        return results
    except Exception:
        _UIA_TL.ctx = None
        return []


def scan_uia_boxes(screen_w: int, screen_h: int, img_w: int, img_h: int, max_items: int = 36) -> list[dict[str, Any]]:
    """Run Set-of-Marks UIA element scan with a 95ms timeout."""
    try:
        return _UIA_POOL.submit(collect_uia_boxes, screen_w, screen_h, img_w, img_h, max_items).result(timeout=0.095)
    except (FuturesTimeout, Exception):
        return []


def wake_accessibility_tree(hwnd: int) -> None:
    """Wake Chromium/Electron accessibility tree once per window via WM_GETOBJECT."""
    if not hwnd or hwnd in _WOKEN_HWNDS:
        return
    _WOKEN_HWNDS.add(hwnd)
    user32 = ctypes.windll.user32
    res_ptr = ctypes.c_void_p()
    user32.SendMessageTimeoutW(hwnd, 0x003D, 0, 1, 0x0002, 300, ctypes.byref(res_ptr))

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_child(ch, _):
        user32.SendMessageTimeoutW(ch, 0x003D, 0, 1, 0x0002, 150, ctypes.byref(res_ptr))
        return True

    user32.EnumChildWindows(hwnd, enum_child, 0)
    time.sleep(0.18)


def collect_uia_map(screen_w: int, screen_h: int) -> UiaMap:
    """Uncapped COM UIA CacheRequest scan of all uncovered visible windows + taskbar."""
    t0 = time.monotonic()
    try:
        UIA, uia, or_cond = get_uia_context()
        user32 = ctypes.windll.user32
        fg = int(user32.GetForegroundWindow() or 0)
        tb = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)

        uncovered = list_uncovered_windows(screen_w, screen_h, fg)
        if not uncovered and fg:
            uncovered = [(fg, "", [])]

        vis_cond = uia.CreateAndCondition(or_cond, uia.CreatePropertyCondition(UIA.UIA_IsOffscreenPropertyId, False))
        cr = uia.CreateCacheRequest()
        cr.AddProperty(UIA.UIA_NamePropertyId)
        cr.AddProperty(UIA.UIA_ControlTypePropertyId)
        cr.AddProperty(UIA.UIA_BoundingRectanglePropertyId)

        targets: list[tuple[str, int, list[tuple[int, int, int, int]]]] = []
        for hwnd, title, upper_occluders in uncovered:
            if hwnd == fg:
                label = "Window"
            else:
                short_title = title[:24].strip() if title else "Other"
                label = f"Window:{short_title}"
            targets.append((label, hwnd, upper_occluders))
        if tb:
            targets.append(("Taskbar", tb, []))

        lines: list[str] = []
        fg_count = 0
        seen: set[tuple[str, int, int]] = set()
        for label, hwnd, upper_occluders in targets:
            if not hwnd:
                continue
            if label != "Taskbar":
                wake_accessibility_tree(hwnd)
            arr = None
            for attempt in range(2):
                try:
                    arr = uia.ElementFromHandle(hwnd).FindAllBuildCache(UIA.TreeScope_Subtree, vis_cond, cr)
                    break
                except Exception:
                    if attempt == 0:
                        time.sleep(0.12)
                        continue
                    arr = None
            n = arr.Length if arr else 0
            if n == 0 and label != "Taskbar":
                _WOKEN_HWNDS.discard(hwnd)
            for i in range(n):
                el = arr.GetElement(i)
                name = (el.CachedName or "").strip().replace("\n", " ")[:48]
                r = el.CachedBoundingRectangle
                bw, bh = r.right - r.left, r.bottom - r.top
                if not name or bw <= 4 or bh <= 4:
                    continue
                if r.right <= 0 or r.bottom <= 0 or r.left >= screen_w or r.top >= screen_h:
                    continue
                cx_px = (r.left + r.right) / 2.0
                cy_px = (r.top + r.bottom) / 2.0
                if upper_occluders and point_is_occluded(cx_px, cy_px, upper_occluders):
                    continue
                nx = min(999, max(0, round(cx_px * 1000.0 / max(1, screen_w))))
                ny = min(999, max(0, round(cy_px * 1000.0 / max(1, screen_h))))
                key = (name, nx, ny)
                if key in seen:
                    continue
                seen.add(key)
                tname = _TYPE_NAMES.get(el.CachedControlType, "Control")
                span = format_slider_span(r.left, r.top, r.right, r.bottom, screen_w, screen_h) if el.CachedControlType == 50015 else ""
                lines.append(f'- [{label}] {tname} "{name}" ({nx}, {ny}){span}')
                if hwnd == fg:
                    fg_count += 1

        dt_ms = (time.monotonic() - t0) * 1000
        log_flow("uia_map", f"wins={len(uncovered)} fg={fg_count} total={len(lines)}", elapsed_ms=dt_ms)
        return UiaMap(text="\n".join(lines), count=len(lines), fg_hwnd=fg, fg_count=fg_count)
    except Exception as exc:
        log_flow("uia_map_err", str(exc)[:120])
        return UiaMap(text="", count=0, fg_hwnd=0)


def scan_uia_map(screen_w: int, screen_h: int) -> UiaMap:
    """Run uncapped UIA map scan across uncovered windows on a COM worker thread."""
    fut = _UIA_POOL.submit(collect_uia_map, screen_w, screen_h)
    try:
        return fut.result(timeout=1.5)
    except FuturesTimeout:
        return UiaMap(text="", count=0, fg_hwnd=0)
    except Exception:
        return UiaMap(text="", count=0, fg_hwnd=0)

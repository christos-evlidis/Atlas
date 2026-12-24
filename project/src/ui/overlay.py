"""Full-screen transparent overlay rendering the animated Atlas drop cursor."""

from __future__ import annotations

import ctypes
import math
import time
from typing import Callable

from PyQt6.QtCore import QRectF, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QWidget

from ..core.win32 import ensure_dpi_aware, exclude_from_capture
from .motion import Flight


class DropOverlay(QWidget):
    """Full-screen transparent, click-through Windows overlay for the Atlas drop cursor."""

    def __init__(self, on_hidden: Callable[[], None] | None = None) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        screen = QApplication.primaryScreen()
        geo = screen.geometry() if screen else QRectF(0, 0, 1920, 1080).toRect()
        self.screen_w = geo.width()
        self.screen_h = geo.height()
        self.dpr = screen.devicePixelRatio() if screen else 1.0
        self.setGeometry(geo)

        self.x = self.screen_w * 0.5
        self.y = 28.0
        self.atlas_x = self.screen_w * 0.5
        self.atlas_y = 28.0
        self.returning_home = False
        self._tilt = 0.0
        self._scale = 1.0
        self._opacity = 0.0
        self.flight: Flight | None = None
        self._on_hidden = on_hidden

        self._timer = QTimer(self)
        self._timer.timeout.connect(self.advance_frame)
        self._timer.start(16)
        exclude_from_capture(int(self.winId()))
        self.hide()

    def showEvent(self, event) -> None:
        exclude_from_capture(int(self.winId()))
        super().showEvent(event)

    def sync_os_cursor(self, x: float, y: float) -> None:
        """Keep the invisible Windows cursor aligned on the custom overlay cursor."""
        try:
            ensure_dpi_aware()
            ctypes.windll.user32.SetCursorPos(round(x * self.dpr), round(y * self.dpr))
        except Exception:
            pass

    def fly_to(self, x: float, y: float, instant: bool = False) -> None:
        lx = x / self.dpr
        ly = y / self.dpr
        if not self.isVisible():
            self.x = self.atlas_x
            self.y = self.atlas_y
            self._opacity = 1.0
            self.show()
            exclude_from_capture(int(self.winId()))
        self.returning_home = False
        try:
            ctypes.windll.user32.SetWindowPos(int(self.winId()), -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        except Exception:
            pass
        if instant:
            self.flight = None
            self.x = lx
            self.y = ly
            self._tilt = 0.0
            self._scale = 1.0
            self.sync_os_cursor(self.x, self.y)
            self.update()
            return
        self.flight = Flight.plan(self.x, self.y, lx, ly, time.monotonic())

    def fly_home(self) -> None:
        if not self.isVisible():
            if self._on_hidden is not None:
                self._on_hidden()
            return
        self.returning_home = True
        self.flight = Flight.plan(self.x, self.y, self.atlas_x, self.atlas_y, time.monotonic())

    def hide_immediately(self) -> None:
        self.flight = None
        self.returning_home = False
        self.hide()

    def advance_frame(self) -> None:
        if not self.isVisible():
            return
        now = time.monotonic()
        if self.flight is not None:
            self.x, self.y, self._tilt, self._scale = self.flight.pose(now)
            self._opacity = 1.0
            if not self.returning_home:
                self.sync_os_cursor(self.x, self.y)
            if self.flight.finished(now):
                self.x, self.y = self.flight.end_x, self.flight.end_y
                self._tilt = 0.0
                self._scale = 1.0
                self.flight = None
                if self.returning_home:
                    self.returning_home = False
                    self.hide()
                    if self._on_hidden is not None:
                        self._on_hidden()
                    return
                self.sync_os_cursor(self.x, self.y)
        else:
            self._opacity = 1.0
            self._tilt = 0.0
            self._scale = 1.0 + 0.04 * math.sin(now * (2 * math.pi / 3.6))
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        p.save()
        p.translate(self.x, self.y)
        p.rotate(self._tilt)
        p.scale(self._scale, self._scale)

        path = QPainterPath()
        path.moveTo(2.6, 3.0)
        path.quadTo(2.0, 0.8, 3.9, 2.2)
        path.lineTo(20.2, 16.6)
        path.quadTo(21.8, 18.0, 19.6, 18.3)
        path.lineTo(11.4, 19.4)
        path.quadTo(10.0, 19.6, 8.9, 20.6)
        path.lineTo(3.8, 25.6)
        path.quadTo(2.2, 27.1, 2.0, 24.9)
        path.closeSubpath()

        fill = QColor(18, 19, 24)
        fill.setAlphaF(self._opacity)
        outline = QColor(94, 198, 255)
        outline.setAlphaF(self._opacity)
        pen = QPen(outline, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        p.setBrush(QBrush(fill))
        p.setPen(pen)
        p.drawPath(path)
        p.restore()
        p.end()
